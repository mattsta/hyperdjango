#!/usr/bin/env python3
# hyper-test: unit
"""Declared event mappings (plan row C9, ``services.hyperpager.mapping``).

Purely — no database, no server:

* a document is refused by name, at the place in it that is wrong: a
  pointer that is not one (no leading '/', a bad '~' escape), a template
  field that is not a pointer or carries a format spec, an action or
  severity word that is not one of its field's, a rule with two sources, a
  timestamp format that is not one, a format on a rule that is not a
  timestamp's, a mapping with no action rule;
* Events v2 fidelity (property): every Events v2 body the ingest model
  accepts maps, under the ``events_v2`` preset, to exactly what
  ``/v2/enqueue`` records from it — action, dedup key, every payload field,
  the details;
* a source's own shape: an events array, ``#/…`` pointers into the
  envelope, a template whose field is missing falling to the next rule, a
  map and its default, a number and a boolean as their JSON text, epoch
  milliseconds, an unreadable time as no time, escaped pointer segments
  ('~1' for '/', '~0' for '~');
* refusals of a payload name the event and the field: an object where text
  is expected, an action word the mapping does not map, an events pointer
  that names no array, more than ``EVENTS_MAX`` events;
* robustness (property): any JSON at all, mapped under a mapping, is events
  or a ``PayloadRefused`` — never another exception;
* the Grafana preset (row C6) maps a real unified-alerting payload — a
  firing alert at its startsAt (the zero endsAt is no time), a resolved one
  at its endsAt, keyed by fingerprint; the Datadog preset (row C7) maps the
  README's payload template — Triggered and Recovered to one key of monitor
  and scope, P1 critical, the time from ``$DATE`` in milliseconds, an
  unknown transition paging with the alert type's severity.

Peak RSS: 210 MB measured (pure; small documents).
"""

import contextlib
from datetime import UTC, datetime

from hypothesis import given, settings
from hypothesis import strategies as st

from hyperdjango.testkit import check, finish, run_main
from services.hyperpager.integration_api import EventIn
from services.hyperpager.mapping import (
    DATADOG,
    EVENTS_MAX,
    EVENTS_V2,
    GRAFANA,
    MappingRefused,
    PayloadRefused,
    compile_mapping,
    map_events,
)
from services.hyperpager.models.events import EventAction, Severity

BASE = {
    "action": [{"value": "trigger"}],
    "summary": [{"value": "s"}],
    "source": [{"value": "x"}],
}


def _refused(document: dict) -> dict[str, list[str]]:
    try:
        compile_mapping(document)
    except MappingRefused as exc:
        return exc.errors
    return {}


def refusals() -> None:
    cases = {
        "summary[0]": {**BASE, "summary": [{"from": "no/slash"}]},
        "source[0]": {**BASE, "source": [{"from": "/a~2b"}]},
        "dedup_key[0]": {**BASE, "dedup_key": [{"template": "x.{name}"}]},
        "group[0]": {**BASE, "group": [{"template": "{/a:>5}"}]},
        "action[0]": {**BASE, "action": [{"from": "/s", "map": {"on": "fire"}}]},
        "severity[0]": {**BASE, "severity": [{"value": "urgent"}]},
        "class[0]": {**BASE, "class": [{"from": "/a", "value": "b"}]},
        "timestamp[0]": {**BASE, "timestamp": [{"from": "/t", "format": "epoch"}]},
        "component[0]": {**BASE, "component": [{"from": "/c", "format": "unix_s"}]},
        "events": {**BASE, "events": "alerts"},
    }
    wrong = {where: _refused(doc) for where, doc in cases.items()}
    check(
        "every wrong place in a document is refused by its path",
        all(where in errors for where, errors in wrong.items()),
        repr(wrong),
    )
    no_action = _refused({"summary": [{"value": "s"}]})
    check("a mapping with no action rule is refused", bool(no_action), repr(no_action))


_TEXT = st.text(
    alphabet=st.characters(
        min_codepoint=32, max_codepoint=0x2FFF, blacklist_categories=("Cs",)
    ),
    min_size=1,
    max_size=30,
)
_EVENTS_V2 = st.fixed_dictionaries(
    {
        "event_action": st.sampled_from(["trigger", "acknowledge", "resolve"]),
        "dedup_key": _TEXT,
        "payload": st.fixed_dictionaries(
            {
                "summary": _TEXT,
                "source": _TEXT,
                "severity": st.sampled_from([s.value for s in Severity]),
            },
            optional={
                "component": _TEXT,
                "group": _TEXT,
                "class": _TEXT,
                "timestamp": st.datetimes(
                    min_value=datetime(2000, 1, 1),
                    max_value=datetime(2100, 1, 1),
                    timezones=st.just(UTC),
                ).map(lambda d: d.isoformat()),
                "custom_details": st.dictionaries(_TEXT, _TEXT, max_size=3),
            },
        ),
    }
)
_V2 = compile_mapping(EVENTS_V2)


@settings(max_examples=150, deadline=None)
@given(_EVENTS_V2)
def _events_v2_fidelity(body: dict) -> None:
    native = EventIn.model_validate(body)
    (mapped,) = map_events(_V2, body)
    assert mapped.action is native.event_action
    assert mapped.dedup_key == native.dedup_key
    stated = native.payload
    assert stated is not None
    payload = mapped.payload
    assert payload is not None
    assert (
        payload.summary,
        payload.source,
        payload.severity,
        payload.timestamp,
        payload.component,
        payload.group,
        payload.event_class,
        payload.custom_details,
    ) == (
        stated.summary,
        stated.source,
        stated.severity,
        stated.timestamp,
        stated.component,
        stated.group,
        stated.event_class,
        stated.custom_details,
    )


def fidelity() -> None:
    _events_v2_fidelity()
    check("events_v2 maps every Events v2 body exactly as /v2/enqueue reads it", True)


SOURCE = compile_mapping(
    {
        "events": "/items",
        "action": [{"from": "/state", "map": {"bad": "trigger", "ok": "resolve"}}],
        "dedup_key": [{"template": "src.{#/org}.{/id}"}, {"from": "/name"}],
        "summary": [{"from": "/title"}, {"template": "{/name} is {/state}"}],
        "source": [{"from": "#/host"}],
        "severity": [{"from": "/level", "map": {"9": "critical"}, "default": "info"}],
        "timestamp": [{"from": "/at", "format": "unix_ms"}],
        "component": [{"from": "/a~1b"}],
        "group": [{"from": "/t~0x"}],
        "class": [{"from": "/flag"}],
        "details": "/meta",
    }
)


def shapes() -> None:
    body = {
        "org": "acme",
        "host": "db-7",
        "items": [
            {
                "state": "bad",
                "id": 7,
                "title": "Disk",
                "level": 9,
                "at": 1767225600000,
                "a/b": "path",
                "t~x": "tilde",
                "flag": True,
                "meta": {"k": [1, 2]},
            },
            {"state": "bad", "name": "cpu", "level": 3, "at": "soon"},
            {"state": "ok", "id": 9},
        ],
    }
    first, second, third = map_events(SOURCE, body)
    p1, p2 = first.payload, second.payload
    assert p1 is not None and p2 is not None
    check(
        "an events array, body pointers, numbers and booleans as JSON text, maps, "
        "epoch ms, escaped segments, details kept",
        first.action is EventAction.TRIGGER
        and first.dedup_key == "src.acme.7"
        and p1.summary == "Disk"
        and p1.source == "db-7"
        and p1.severity is Severity.CRITICAL
        and p1.timestamp == datetime(2026, 1, 1, tzinfo=UTC)
        and p1.component == "path"
        and p1.group == "tilde"
        and p1.event_class == "true"
        and p1.custom_details == {"k": [1, 2]},
        repr(first),
    )
    check(
        "a template with a missing field falls to the next rule; an unmapped value "
        "takes the default; an unreadable time is no time",
        second.dedup_key == "cpu"
        and p2.summary == "cpu is bad"
        and p2.severity is Severity.INFO
        and p2.timestamp is None
        and third.action is EventAction.RESOLVE
        and third.dedup_key == "src.acme.9"
        and third.payload is None,
        repr((second, third)),
    )
    refusals_named: dict[str, list[str]] = {}
    for body_case in (
        {"host": "h", "items": [{"state": "bad", "id": 1, "title": {"x": 1}}]},
        {"host": "h", "items": [{"state": "weird", "id": 1}]},
        {"host": "h", "items": {"not": "a list"}},
        {
            "host": "h",
            "items": [{"state": "ok", "id": n} for n in range(EVENTS_MAX + 1)],
        },
    ):
        try:
            map_events(SOURCE, body_case)
        except PayloadRefused as exc:
            refusals_named.update(exc.errors)
    check(
        "a payload's refusals name the event and the field",
        {"events[0].summary", "events[0].action", "events"} <= set(refusals_named),
        repr(refusals_named),
    )


_JSON = st.recursive(
    st.none()
    | st.booleans()
    | st.integers()
    | st.floats(allow_nan=False)
    | st.text(max_size=8),
    lambda inner: (
        st.lists(inner, max_size=4)
        | st.dictionaries(
            st.sampled_from(["items", "state", "id", "title", "host", "at", "org"]),
            inner,
            max_size=5,
        )
    ),
    max_leaves=20,
)


@settings(max_examples=300, deadline=None)
@given(_JSON)
def _never_crashes(body) -> None:
    with contextlib.suppress(PayloadRefused):
        map_events(SOURCE, body)


def robustness() -> None:
    _never_crashes()
    check("any JSON maps to events or a named refusal, never a crash", True)


GRAFANA_BODY = {
    "receiver": "hyperpager",
    "status": "firing",
    "orgId": 1,
    "alerts": [
        {
            "status": "firing",
            "labels": {
                "alertname": "HighCPU",
                "grafana_folder": "Infra",
                "instance": "web-3",
                "severity": "critical",
            },
            "annotations": {"summary": "CPU over 90% on web-3"},
            "startsAt": "2026-11-02T10:00:00Z",
            "endsAt": "0001-01-01T00:00:00Z",
            "generatorURL": "https://grafana.example/alerting/grafana/x/view",
            "fingerprint": "8a2f1c0d9e3b4a75",
            "silenceURL": "https://grafana.example/alerting/silence/new",
            "values": {"B": 93.5},
            "valueString": "[ var='B' value=93.5 ]",
        },
        {
            "status": "resolved",
            "labels": {"alertname": "DiskSlow", "grafana_folder": "Infra"},
            "annotations": {},
            "startsAt": "2026-11-02T09:00:00Z",
            "endsAt": "2026-11-02T09:40:00Z",
            "fingerprint": "1b2c3d4e5f607182",
        },
    ],
    "groupLabels": {"alertname": "HighCPU"},
    "commonLabels": {"grafana_folder": "Infra"},
    "externalURL": "https://grafana.example/",
    "version": "1",
    "groupKey": '{}:{alertname="HighCPU"}',
    "truncatedAlerts": 0,
    "title": "[FIRING:1] HighCPU Infra",
    "state": "alerting",
    "message": "**Firing** …",
}


def grafana() -> None:
    fire, done = map_events(compile_mapping(GRAFANA), GRAFANA_BODY)
    payload = fire.payload
    assert payload is not None
    check(
        "Grafana: a firing alert is a trigger keyed by its fingerprint, at startsAt "
        "(its zero endsAt is no time); a resolved one a resolve at endsAt",
        fire.action is EventAction.TRIGGER
        and fire.dedup_key == "grafana.8a2f1c0d9e3b4a75"
        and payload.summary == "CPU over 90% on web-3"
        and payload.source == "web-3"
        and payload.severity is Severity.CRITICAL
        and payload.event_class == "HighCPU"
        and payload.group == '{}:{alertname="HighCPU"}'
        and fire.timestamp == datetime(2026, 11, 2, 10, tzinfo=UTC)
        and payload.custom_details["values"] == {"B": 93.5}
        and done.action is EventAction.RESOLVE
        and done.dedup_key == "grafana.1b2c3d4e5f607182"
        and done.timestamp == datetime(2026, 11, 2, 9, 40, tzinfo=UTC),
        repr((fire, done)),
    )


def _datadog(transition: str, **extra: str) -> dict[str, str]:
    return {
        "id": "7412340001",
        "alert_id": "8842",
        "transition": transition,
        "title": "[P1] Error rate high on checkout",
        "message": "error rate 7% > 5%",
        "priority": "P1",
        "type": "error",
        "date": "1762077600000",
        "hostname": "",
        "scope": "service:checkout",
        **extra,
    }


def datadog() -> None:
    rule = compile_mapping(DATADOG)
    (fire,) = map_events(rule, _datadog("Triggered"))
    (done,) = map_events(rule, _datadog("Recovered"))
    (odd,) = map_events(rule, _datadog("Escalated", priority="", type="warning"))
    payload = fire.payload
    assert payload is not None and odd.payload is not None
    check(
        "Datadog: Triggered is a trigger keyed by monitor and scope, P1 critical, at "
        "$DATE (ms); Recovered resolves the same key; an unknown transition pages, "
        "its severity from the alert type",
        fire.action is EventAction.TRIGGER
        and fire.dedup_key == "datadog.8842.service:checkout"
        and payload.summary == "[P1] Error rate high on checkout"
        and payload.source == "service:checkout"
        and payload.severity is Severity.CRITICAL
        and fire.timestamp == datetime(2025, 11, 2, 10, tzinfo=UTC)
        and done.action is EventAction.RESOLVE
        and done.dedup_key == fire.dedup_key
        and odd.action is EventAction.TRIGGER
        and odd.payload.severity is Severity.WARNING,
        repr((fire, done, odd)),
    )


def main() -> bool:
    refusals()
    fidelity()
    shapes()
    robustness()
    grafana()
    datadog()
    return finish()


if __name__ == "__main__":
    run_main(main)
