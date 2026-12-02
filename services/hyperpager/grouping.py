"""Alert grouping beyond dedup (plan row C12, research note R4, decision D24).

Dedup makes one condition of one source one alert (its key). Grouping
decides which DIFFERENT alerts of a service are one incident. One pure
function, :func:`choose`, decides it — called by the event intake
(``incidents.on_alerts``) with the service's open incidents read under its
lock, and by the evaluation (``grouping_eval``) replaying a labelled corpus,
so what is measured is what runs.

The modes (``models.catalog.Grouping``):

* ``per_alert`` — every alert its own incident (the default: R4 §4.5);
* ``window`` — the service's open incident TRIGGERED within the window
  (fixed from its opening, row B3);
* ``content`` — the open incident whose grouping KEY is the alert's: the
  digest of the values of the service's ``grouping_fields`` (every one
  equal, an absent field equal only to absent — PagerDuty's "All",
  Alertmanager's ``group_by``), LAST GROUPED INTO within the window (it
  rolls; an incident older than ``GROUPING_WINDOW_MAX_SECONDS`` takes no
  more). No fields: there is nothing to compare, every alert is its own;
* ``similar`` — the open incident whose token set is most like the alert's
  (exact Jaccard at least the service's percent; ties to the most recently
  grouped), last grouped into within the window (it rolls, as content).

An alert's TOKENS (:func:`tokens_of`): ``name=value`` for the event's
source, component, group and class and each label, and the summary's words
lowercased with digit runs masked (``disk 91% on db-7`` and ``disk 93% on
db-7`` are one token set) — at most :data:`TOKENS_MAX`, the smallest kept.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from fractions import Fraction

from hyperdjango.canonical import content_digest
from hyperdjango.exceptions import register_exception_status
from hyperdjango.immortal import immortal, pin_class
from services.hyperpager.decide import ServiceView, event_facts
from services.hyperpager.models.catalog import (
    GROUPING_FIELD_MAX,
    GROUPING_FIELDS_MAX,
    GROUPING_WINDOW_MAX_SECONDS,
    Grouping,
    PagerService,
)
from services.hyperpager.models.events import PagerEvent
from services.hyperpager.rules.catalog import field_spec
from services.hyperpager.rules.model import Stage
from services.hyperpager.rules.semantics import Fact, facts_to_json

TOKENS_MAX = 64
"""The tokens an alert's set keeps (an incident stores its opener's)."""
TOKEN_MAX = 64
"""The longest token kept whole (a longer one is cut)."""
SIMILAR_CANDIDATES_MAX = 50
"""The open incidents ``similar`` compares an alert with (the most recently
grouped into): the comparison is exact, the candidates bounded."""
GROUPING_AGE_MAX = timedelta(seconds=GROUPING_WINDOW_MAX_SECONDS)
"""A rolling window groups into an incident at most this old."""

_TOKEN_FIELDS = ("event.source", "event.component", "event.group", "event.class")
_WORD = immortal(re.compile(r"\w+"))
_DIGITS = immortal(re.compile(r"\d+"))
_NOT_FIELDS = frozenset({"event.action"})


class GroupingRefused(ValueError):
    """A grouping setting that is not one (400)."""


register_exception_status(GroupingRefused, 400, safe_detail=True)


@dataclass(frozen=True, slots=True)
class GroupingConfig:
    """How one alert is grouped: the mode and window (a rule's, else its
    service's), the service's fields and threshold."""

    mode: Grouping
    window_seconds: int
    fields: tuple[str, ...] = ()
    similarity_percent: int = 60

    @property
    def groups(self) -> bool:
        """Whether an alert may join an incident it did not open."""
        if self.window_seconds <= 0:
            return False
        match self.mode:
            case Grouping.PER_ALERT:
                return False
            case Grouping.CONTENT:
                return bool(self.fields)
            case _:
                return True

    @property
    def window(self) -> timedelta:
        return timedelta(seconds=self.window_seconds)


@dataclass(frozen=True, slots=True)
class Signature:
    """What an alert is compared by: its key (the digest of its fields'
    values) and its tokens."""

    key: str
    tokens: frozenset[str]


@dataclass(frozen=True, slots=True)
class OpenIncident:
    """An open incident as grouping reads it."""

    id: int
    key: str
    tokens: frozenset[str]
    triggered_at: datetime
    grouped_at: datetime


@dataclass(frozen=True, slots=True)
class Choice:
    """Where an alert goes: an incident (None: a new one), and the
    similarity it was chosen with (``similar`` only)."""

    incident_id: int | None
    similarity: Fraction | None = None


for _cls in (GroupingConfig, Signature, OpenIncident, Choice):
    pin_class(_cls)


def checked_fields(fields: Sequence[str]) -> tuple[str, ...]:
    """``fields`` as the service stores them: each an event field or label
    by the rules' names, none twice, at most ``GROUPING_FIELDS_MAX``."""
    if len(fields) > GROUPING_FIELDS_MAX:
        raise GroupingRefused(f"at most {GROUPING_FIELDS_MAX} grouping fields")
    out: list[str] = []
    for name in fields:
        parts = tuple(name.split("."))
        if (
            len(name) > GROUPING_FIELD_MAX
            or parts[0] not in ("event", "labels")
            or name in _NOT_FIELDS
            or field_spec(Stage.INCIDENT, parts) is None
        ):
            raise GroupingRefused(
                f"{name[:GROUPING_FIELD_MAX]!r} is not an event field or label "
                "(event.component, labels.cluster, event.details.region …)"
            )
        if name in out:
            raise GroupingRefused(f"{name} is named twice")
        out.append(name)
    return tuple(out)


def checked_config(
    mode: Grouping,
    window_seconds: int,
    fields: Sequence[str],
    similarity_percent: int,
) -> GroupingConfig:
    """A service's grouping settings, refused by name when they are not
    ones: a mode that groups needs a window, ``content`` at least one
    field."""
    if not 0 <= window_seconds <= GROUPING_WINDOW_MAX_SECONDS:
        raise GroupingRefused(
            f"a grouping window is 0 to {GROUPING_WINDOW_MAX_SECONDS} seconds"
        )
    if not 1 <= similarity_percent <= 100:
        raise GroupingRefused("a similarity is 1 to 100 percent")
    checked = checked_fields(fields)
    if mode is not Grouping.PER_ALERT and window_seconds == 0:
        raise GroupingRefused(f"{mode.value} grouping needs a window")
    if mode is Grouping.CONTENT and not checked:
        raise GroupingRefused("content grouping compares at least one field")
    return GroupingConfig(mode, window_seconds, checked, similarity_percent)


def facts_of(event: PagerEvent, view: ServiceView) -> dict[str, Fact]:
    """What an alert is grouped by: what the event that decides it states,
    and the labels the event-stage rules gave it."""
    facts = event_facts(event, view.service, view.team_name)
    for key, value in event.labels.items():
        facts[f"labels.{key}"] = value
    return facts


def service_config(service: PagerService) -> GroupingConfig:
    """The service's grouping settings."""
    return GroupingConfig(
        service.grouping,
        service.grouping_window_seconds,
        tuple(service.grouping_fields),
        service.grouping_similarity_percent,
    )


def override(
    base: GroupingConfig, mode: Grouping | None, window_seconds: int | None
) -> GroupingConfig:
    """``base`` (a service's settings, or a candidate for them) with what a
    rule decided (``set grouping`` / ``set grouping_window``) in its place."""
    if mode is None and window_seconds is None:
        return base
    return GroupingConfig(
        base.mode if mode is None else mode,
        base.window_seconds if window_seconds is None else window_seconds,
        base.fields,
        base.similarity_percent,
    )


def decided(base: GroupingConfig, event: PagerEvent | None) -> GroupingConfig:
    """``base`` with what a rule decided on ``event``."""
    if event is None:
        return base
    return override(base, event.grouping, event.grouping_window_seconds)


def config_of(service: PagerService, event: PagerEvent | None) -> GroupingConfig:
    """How an alert ``event`` decides is grouped on ``service``."""
    return decided(service_config(service), event)


def tokens_of(facts: Mapping[str, Fact]) -> frozenset[str]:
    """An alert's token set (module docstring)."""
    found: set[str] = set()
    for name in _TOKEN_FIELDS:
        value = facts.get(name)
        if isinstance(value, str):
            found.add(f"{name.removeprefix('event.')}={value}"[:TOKEN_MAX])
    for name, value in facts.items():
        if name.startswith("labels.") and isinstance(value, str):
            found.add(f"{name}={value}"[:TOKEN_MAX])
    summary = facts.get("event.summary")
    if isinstance(summary, str):
        found.update(
            _DIGITS.sub("#", word)[:TOKEN_MAX]
            for word in _WORD.findall(summary.lower())
        )
    return frozenset(sorted(found)[:TOKENS_MAX])


def signature(facts: Mapping[str, Fact], config: GroupingConfig) -> Signature:
    """The alert's key over ``config.fields`` and its tokens."""
    stated = facts_to_json(
        {name: facts[name] for name in config.fields if name in facts}
    )
    canonical = [[name, stated.get(name)] for name in config.fields]
    key = content_digest(canonical) if config.fields else ""
    return Signature(key, tokens_of(facts))


def jaccard(a: frozenset[str], b: frozenset[str]) -> Fraction:
    """|a ∩ b| / |a ∪ b| exactly (two empty sets: 0 — nothing in common)."""
    union = len(a | b)
    return Fraction(len(a & b), union) if union else Fraction(0)


def in_window(incident: OpenIncident, config: GroupingConfig, at: datetime) -> bool:
    """Whether ``incident`` still takes alerts at ``at`` under ``config``."""
    if config.mode is Grouping.WINDOW:
        return incident.triggered_at >= at - config.window
    return (
        incident.grouped_at >= at - config.window
        and incident.triggered_at >= at - GROUPING_AGE_MAX
    )


def _recent(incidents: Sequence[OpenIncident]) -> list[OpenIncident]:
    """The most recently grouped into, at most ``SIMILAR_CANDIDATES_MAX`` —
    the bound the intake's query applies too."""
    return sorted(incidents, key=lambda i: (i.grouped_at, i.id), reverse=True)[
        :SIMILAR_CANDIDATES_MAX
    ]


def choose(
    sig: Signature,
    config: GroupingConfig,
    at: datetime,
    open_incidents: Sequence[OpenIncident],
) -> Choice:
    """Where an alert of ``sig`` goes at ``at``: one of ``open_incidents``
    (the service's, open), or a new incident."""
    if not config.groups:
        return Choice(None)
    live = [i for i in open_incidents if in_window(i, config, at)]
    match config.mode:
        case Grouping.WINDOW:
            best = max(live, key=lambda i: (i.triggered_at, i.id), default=None)
            return Choice(None if best is None else best.id)
        case Grouping.CONTENT:
            same = _recent([i for i in live if i.key == sig.key])
            return Choice(same[0].id if same else None)
        case _:
            threshold = Fraction(config.similarity_percent, 100)
            alike = [
                (score, i)
                for i in _recent(live)
                if (score := jaccard(sig.tokens, i.tokens)) >= threshold
            ]
            if not alike:
                return Choice(None)
            score, best = max(alike, key=lambda p: (p[0], p[1].grouped_at, p[1].id))
            return Choice(best.id, score)


__all__ = [
    "GROUPING_AGE_MAX",
    "SIMILAR_CANDIDATES_MAX",
    "TOKENS_MAX",
    "Choice",
    "GroupingConfig",
    "GroupingRefused",
    "OpenIncident",
    "Signature",
    "checked_config",
    "checked_fields",
    "choose",
    "config_of",
    "decided",
    "facts_of",
    "override",
    "in_window",
    "jaccard",
    "service_config",
    "signature",
    "tokens_of",
]
