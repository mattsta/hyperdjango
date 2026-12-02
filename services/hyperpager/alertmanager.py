"""Prometheus Alertmanager as an event source (plan row C5).

Alertmanager posts one notification per alert group (webhook payload
version 4): the group's ``status``, its ``groupKey``, and the group's
``alerts`` — each with its own ``status`` (``firing`` or ``resolved``),
``labels``, ``annotations``, ``startsAt``/``endsAt`` and ``fingerprint`` (a
hash of its label set, the same while it fires and when it resolves).
:func:`normalize` maps a notification to the events HyperPager records,
purely — no database, no clock:

* one event per alert, in the order the notification lists them: a firing
  alert is a ``trigger``, a resolved one a ``resolve``;
* its ``dedup_key`` is ``am.<fingerprint>`` — every notification of one
  alert names one HyperPager alert (repeats coalesce, a resolve closes it,
  a later firing opens a new lifetime); an alert with no fingerprint is
  keyed by the SHA-256 of its sorted label set, which is what the
  fingerprint is a hash of;
* when it happened: ``startsAt`` for a firing alert, ``endsAt`` for a
  resolved one (Alertmanager's zero time — year 1 — is no time);
* what it says: ``summary`` the ``summary`` annotation, else the
  ``description``, else the ``alertname``; ``source`` the ``instance``
  label, else ``job``, else the receiver; ``component`` the ``job``;
  ``class`` the ``alertname``; ``group`` the notification's ``groupKey``
  (hashed when longer than a field holds) — so rules and grouping see one
  Alertmanager group as one group;
* ``severity`` from the ``severity`` label (:data:`SEVERITIES`; anything
  else is ``warning``), the label itself kept;
* ``custom_details`` keeps the rest exactly: the alert's labels and
  annotations, its generator URL and fingerprint, and the notification's
  receiver, external URL, group key and group labels.

A notification of more than :data:`ALERTS_MAX` alerts is refused whole;
Alertmanager's ``max_alerts`` should be set at or below it.
"""

import re
from datetime import UTC, datetime

from hyperdjango.canonical import content_digest
from hyperdjango.enums import Enum
from hyperdjango.immortal_compat import immortal
from hyperdjango.native import sha256_hex
from hyperdjango.types import JSONObject
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from services.hyperpager.events import EventPayload, StatedEvent, shown_text
from services.hyperpager.models.events import (
    SHORT_TEXT_MAX,
    SUMMARY_MAX,
    EventAction,
    Severity,
)

ALERTS_MAX = 500
"""The most alerts one notification may carry."""
LABEL_TEXT_MAX = 8192
URL_MAX = 2048
FINGERPRINT_MAX = 64
DEDUP_PREFIX = "am."

SEVERITIES: frozendict[str, Severity] = frozendict(
    {
        "critical": Severity.CRITICAL,
        "page": Severity.CRITICAL,
        "error": Severity.ERROR,
        "high": Severity.ERROR,
        "warning": Severity.WARNING,
        "warn": Severity.WARNING,
        "medium": Severity.WARNING,
        "info": Severity.INFO,
        "low": Severity.INFO,
        "none": Severity.INFO,
    }
)
"""The ``severity`` label's words and what they mean here (case-blind)."""
DEFAULT_SEVERITY = Severity.WARNING

# Alertmanager writes 0001-01-01T00:00:00Z for "no end yet".
_NO_TIME_BEFORE = datetime(1971, 1, 1, tzinfo=UTC)


class AlertmanagerState(Enum):
    FIRING = "firing"
    RESOLVED = "resolved"


class AlertIn(BaseModel):
    """One alert of a notification."""

    status: AlertmanagerState
    # What a source writes in its labels and annotations is kept exactly —
    # controls included (an escape sequence pasted into a description); the
    # display fields made from them are cleaned (``_shown``).
    labels: dict[str, str] = VField(default_factory=dict, allow_control_chars=True)
    annotations: dict[str, str] = VField(default_factory=dict, allow_control_chars=True)
    starts_at: datetime | None = VField(default=None, alias="startsAt")
    ends_at: datetime | None = VField(default=None, alias="endsAt")
    generator_url: str = VField(default="", max_length=URL_MAX, alias="generatorURL")
    fingerprint: str = VField(default="", max_length=FINGERPRINT_MAX)


class NotificationIn(BaseModel):
    """One Alertmanager webhook notification (payload version 4)."""

    version: str = VField(default="4", max_length=8)
    group_key: str = VField(
        default="",
        max_length=LABEL_TEXT_MAX,
        alias="groupKey",
        allow_control_chars=True,
    )
    truncated_alerts: int = VField(default=0, ge=0, alias="truncatedAlerts")
    status: AlertmanagerState
    receiver: str = VField(default="", max_length=SHORT_TEXT_MAX)
    group_labels: dict[str, str] = VField(
        default_factory=dict, alias="groupLabels", allow_control_chars=True
    )
    common_labels: dict[str, str] = VField(
        default_factory=dict, alias="commonLabels", allow_control_chars=True
    )
    common_annotations: dict[str, str] = VField(
        default_factory=dict, alias="commonAnnotations", allow_control_chars=True
    )
    external_url: str = VField(default="", max_length=URL_MAX, alias="externalURL")
    alerts: list[AlertIn] = VField(default_factory=list, max_length=ALERTS_MAX)


def _instant(value: datetime | None) -> datetime | None:
    return None if value is None or value < _NO_TIME_BEFORE else value


_CONTROLS = immortal(re.compile("[\x01-\x08\x0b\x0c\x0e-\x1f]"))


def _shown(text: str, limit: int) -> str:
    return shown_text(text, limit)


def dedup_key_of(alert: AlertIn) -> str:
    """``am.<fingerprint>``, or ``am.`` and the content digest of the label
    set when it has none."""
    if alert.fingerprint:
        return DEDUP_PREFIX + alert.fingerprint

    return DEDUP_PREFIX + content_digest(dict(alert.labels))


def group_of(group_key: str) -> str:
    """The notification's group key as an event's ``group`` (hashed, stably,
    when longer than the field or holding a control a field refuses)."""
    if len(group_key) <= SHORT_TEXT_MAX and _CONTROLS.search(group_key) is None:
        return group_key
    return "am-group." + sha256_hex(group_key.encode("utf-8"))


def severity_of(labels: dict[str, str]) -> Severity:
    return SEVERITIES.get(labels.get("severity", "").strip().lower(), DEFAULT_SEVERITY)


def normalize(note: NotificationIn) -> list[StatedEvent]:
    """The events one notification states (module docstring)."""
    group = group_of(note.group_key)
    out: list[StatedEvent] = []
    for alert in note.alerts:
        labels, notes = alert.labels, alert.annotations
        name = labels.get("alertname", "")
        details: JSONObject = {
            "labels": dict(labels),
            "annotations": dict(notes),
            "generator_url": alert.generator_url,
            "fingerprint": alert.fingerprint,
            "receiver": note.receiver,
            "external_url": note.external_url,
            "group_key": note.group_key,
            "group_labels": dict(note.group_labels),
        }
        firing = alert.status is AlertmanagerState.FIRING
        stamp = _instant(alert.starts_at if firing else alert.ends_at)
        summary = (
            notes.get("summary")
            or notes.get("description")
            or name
            or "Alertmanager alert"
        )
        payload = EventPayload(
            summary=_shown(summary, SUMMARY_MAX),
            source=_shown(
                labels.get("instance")
                or labels.get("job")
                or note.receiver
                or "alertmanager",
                SHORT_TEXT_MAX,
            ),
            severity=severity_of(labels),
            timestamp=stamp,
            component=_shown(labels.get("job", ""), SHORT_TEXT_MAX),
            group=group,
            event_class=_shown(name, SHORT_TEXT_MAX),
            custom_details=details,
        )
        out.append(
            StatedEvent(
                action=EventAction.TRIGGER if firing else EventAction.RESOLVE,
                dedup_key=dedup_key_of(alert),
                # A resolve states no payload (Events v2): the alert is named
                # by its key, and its last trigger's content stands.
                payload=payload if firing else None,
                timestamp=stamp,
            )
        )
    return out


__all__ = [
    "ALERTS_MAX",
    "DEFAULT_SEVERITY",
    "SEVERITIES",
    "AlertIn",
    "AlertmanagerState",
    "NotificationIn",
    "dedup_key_of",
    "group_of",
    "normalize",
    "severity_of",
]
