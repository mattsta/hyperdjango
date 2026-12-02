"""What a rule may read and decide, per stage and scope.

The one table the validator (``check``), the reference semantics
(``semantics``) and the evaluator (``evaluate``) read -- and the one the
published reference (``docs/hyperpager-rules.md``) is generated from:

* :data:`FIELDS` — the fields a condition may name at each stage, each with
  its type (:class:`FieldType`), and :data:`FAMILIES`, the prefixes whose
  deeper paths are open-ended (``labels.<key>``, ``event.details.<path>``);
* :data:`SETTABLE` — the ``set <name> <value>`` decisions of each stage and
  what their value may be; :data:`ACTIONS` — the action kinds each stage
  takes; :func:`decision_of` — the decision field an action decides (first
  match per decision field, scope precedence and locks are by this key);
* :class:`Scope` — where a rule set lives, narrowest last, and the stages a
  scope may hold rules for.

A field that is absent from an input makes every comparison on it false;
``exists`` asks whether it is there.
"""

from dataclasses import dataclass

from hyperdjango.enums import Enum
from hyperdjango.immortal import pin_class
from services.hyperpager.models.catalog import (
    ACK_TIMEOUT_MAX_MINUTES,
    AUTO_RESOLVE_MAX_MINUTES,
    GROUPING_WINDOW_MAX_SECONDS,
    Grouping,
    ResolutionRule,
)
from services.hyperpager.models.events import EventAction
from services.hyperpager.models.events import Severity as EventSeverity
from services.hyperpager.models.incidents import Urgency
from services.hyperpager.rules.model import (
    FIELD_PARTS_MAX,
    Action,
    Label,
    LevelBehaviour,
    PageVia,
    Quiet,
    Route,
    RouteKind,
    SetField,
    Stage,
    Suppress,
)

PRIORITY_MIN = 1
PRIORITY_MAX = 5
"""An incident's priority: 1 (most urgent) to 5."""


class FieldType(Enum):
    TEXT = "text"
    """A string: == != in not in matches (a glob, case-sensitive)."""
    ENUM = "enum"
    """One of a closed set of words: == != in not in."""
    NUMBER = "number"
    """An exact number: == != < <= > >= in not in."""
    BOOL = "bool"
    """true or false: == !=."""
    JSON = "json"
    """Whatever a source sent (``event.details.*``): a string, number, true,
    false or null; compared by what it turns out to be."""


@dataclass(frozen=True, slots=True)
class FieldSpec:
    type: FieldType
    values: frozenset[str] = frozenset()
    """An ENUM field's words."""
    doc: str = ""


def _enum(values: type[Enum], doc: str) -> FieldSpec:
    return FieldSpec(FieldType.ENUM, frozenset(v.value for v in values), doc)


_TEXT = FieldType.TEXT

_SERVICE: frozendict[str, FieldSpec] = frozendict(
    {
        "service.name": FieldSpec(_TEXT, doc="the service the event or incident is on"),
        "team.name": FieldSpec(_TEXT, doc="the service's team (absent: no team)"),
        "service.in_maintenance": FieldSpec(
            FieldType.BOOL,
            doc="a maintenance window of the service covers the decision's instant",
        ),
    }
)

_EVENT: frozendict[str, FieldSpec] = frozendict(
    {
        "event.action": _enum(EventAction, "trigger, acknowledge or resolve"),
        "event.severity": _enum(
            EventSeverity, "what the source says (absent on ack/resolve)"
        ),
        "event.summary": FieldSpec(_TEXT, doc="the source's one-line summary"),
        "event.source": FieldSpec(_TEXT, doc="the affected system (host, region …)"),
        "event.component": FieldSpec(
            _TEXT, doc="the part of the source that failed (Alertmanager: `job`)"
        ),
        "event.group": FieldSpec(
            _TEXT,
            doc="a grouping the source states (Alertmanager: the notification's groupKey)",
        ),
        "event.class": FieldSpec(
            _TEXT, doc="the kind of problem (Alertmanager: `alertname`)"
        ),
        "event.dedup_key": FieldSpec(
            _TEXT, doc="the alert key: one open alert per (service, dedup_key)"
        ),
        "event.hops": FieldSpec(
            FieldType.NUMBER,
            doc="automated moves that led to it (its Hyper-Origin chain); 0 from a monitor",
        ),
    }
)

_INCIDENT: frozendict[str, FieldSpec] = frozendict(
    {
        "incident.title": FieldSpec(
            _TEXT, doc="the summary of the alert that opened it"
        ),
        "incident.urgency": _enum(Urgency, "high or low"),
        "incident.priority": FieldSpec(
            FieldType.NUMBER, doc="1 (most urgent) to 5; absent: none"
        ),
        "incident.triggers": FieldSpec(
            FieldType.NUMBER, doc="times it triggered, the first included"
        ),
        "incident.alert_count": FieldSpec(
            FieldType.NUMBER, doc="alerts grouped into it so far"
        ),
    }
)

_LEVEL: frozendict[str, FieldSpec] = frozendict(
    {
        "level.number": FieldSpec(
            FieldType.NUMBER, doc="the escalation level paging, from 1"
        )
    }
)

_RECIPIENT: frozendict[str, FieldSpec] = frozendict(
    {
        "recipient.quiet": FieldSpec(
            FieldType.BOOL, doc="inside the person's quiet hours now"
        ),
        "recipient.username": FieldSpec(_TEXT, doc="the person being paged"),
    }
)

FIELDS: frozendict[Stage, frozendict[str, FieldSpec]] = frozendict(
    {
        Stage.EVENT: frozendict(_EVENT | _SERVICE),
        Stage.INCIDENT: frozendict(_INCIDENT | _EVENT | _SERVICE),
        Stage.PAGE: frozendict(_INCIDENT | _SERVICE | _LEVEL | _RECIPIENT),
        Stage.LEVEL: frozendict(_INCIDENT | _SERVICE | _LEVEL),
    }
)
"""The exact fields of each stage."""


@dataclass(frozen=True, slots=True)
class Family:
    """``<prefix>.<1 to max_parts more>``: an open-ended field family."""

    spec: FieldSpec
    max_parts: int


_LABELS = Family(FieldSpec(_TEXT, doc="a label an event rule set"), 1)
_DETAILS = Family(
    FieldSpec(FieldType.JSON, doc="the event's custom_details, by path"),
    FIELD_PARTS_MAX - 2,
)

FAMILIES: frozendict[Stage, frozendict[str, Family]] = frozendict(
    {
        # An event's labels are DECIDED at its stage (``label k = v``), read
        # from the incident stage on: no event states any.
        Stage.EVENT: frozendict({"event.details": _DETAILS}),
        Stage.INCIDENT: frozendict({"labels": _LABELS, "event.details": _DETAILS}),
        Stage.PAGE: frozendict({"labels": _LABELS}),
        Stage.LEVEL: frozendict({"labels": _LABELS}),
    }
)


def field_spec(stage: Stage, parts: tuple[str, ...]) -> FieldSpec | None:
    """What ``parts`` names at ``stage`` (None: nothing)."""
    exact = FIELDS[stage].get(".".join(parts))
    if exact is not None:
        return exact
    for cut in (1, 2):
        family = FAMILIES[stage].get(".".join(parts[:cut]))
        if family is not None and 1 <= len(parts) - cut <= family.max_parts:
            return family.spec
    return None


def field_names(stage: Stage) -> tuple[str, ...]:
    """Every field ``stage`` names, families as ``<prefix>.*`` (for errors)."""
    return (*FIELDS[stage], *(f"{p}.*" for p in FAMILIES[stage]))


# ── Decisions ────────────────────────────────────────────────────────────────


class ValueKind(Enum):
    ENUM = "enum"
    INTEGER = "integer"
    DURATION = "duration"


@dataclass(frozen=True, slots=True)
class SetSpec:
    """What ``set <name>`` takes: an enum word, an integer in
    ``low``..``high``, or a duration of at most ``high`` seconds."""

    kind: ValueKind
    values: frozenset[str] = frozenset()
    low: int = 0
    high: int = 0
    doc: str = ""


_URGENCY = SetSpec(
    ValueKind.ENUM, frozenset(u.value for u in Urgency), doc="high or low"
)
_PRIORITY = SetSpec(
    ValueKind.INTEGER, low=PRIORITY_MIN, high=PRIORITY_MAX, doc="1 to 5"
)

SETTABLE: frozendict[Stage, frozendict[str, SetSpec]] = frozendict(
    {
        Stage.EVENT: frozendict(
            {
                "severity": SetSpec(
                    ValueKind.ENUM,
                    frozenset(s.value for s in EventSeverity),
                    doc="the event's severity",
                ),
                "urgency": _URGENCY,
                "priority": _PRIORITY,
                "grouping": SetSpec(
                    ValueKind.ENUM,
                    frozenset(g.value for g in Grouping),
                    doc="how an alert it opens joins an incident (default: the service's)",
                ),
                "grouping_window": SetSpec(
                    ValueKind.DURATION,
                    high=GROUPING_WINDOW_MAX_SECONDS,
                    doc="how long an incident takes the alerts grouping joins to it",
                ),
            }
        ),
        Stage.INCIDENT: frozendict(
            {
                "urgency": _URGENCY,
                "priority": _PRIORITY,
                "ack_timeout": SetSpec(
                    ValueKind.DURATION,
                    high=ACK_TIMEOUT_MAX_MINUTES * 60,
                    doc="acknowledged this long and still open: it triggers again (0s: never)",
                ),
                "auto_resolve": SetSpec(
                    ValueKind.DURATION,
                    high=AUTO_RESOLVE_MAX_MINUTES * 60,
                    doc="open this long since it last triggered: it resolves (0s: never)",
                ),
                "resolution": SetSpec(
                    ValueKind.ENUM,
                    frozenset(r.value for r in ResolutionRule),
                    doc="when its alerts resolve it",
                ),
            }
        ),
        Stage.PAGE: frozendict(),
        Stage.LEVEL: frozendict(),
    }
)

ACTIONS: frozendict[Stage, frozenset[type[Action]]] = frozendict(
    {
        Stage.EVENT: frozenset({Suppress, SetField, Route, Label}),
        Stage.INCIDENT: frozenset({SetField, Route}),
        Stage.PAGE: frozenset({PageVia, Quiet}),
        Stage.LEVEL: frozenset({LevelBehaviour}),
    }
)

ROUTE_KINDS: frozendict[Stage, frozenset[RouteKind]] = frozendict(
    {
        Stage.EVENT: frozenset({RouteKind.SERVICE}),
        Stage.INCIDENT: frozenset({RouteKind.POLICY}),
        Stage.PAGE: frozenset(),
        Stage.LEVEL: frozenset(),
    }
)
"""An event is routed to a service; an incident to an escalation policy."""

DELIVERY = "delivery"
"""The decision every ``page via`` of a rule makes together: the channels
and delays of one person's page."""


def decision_of(action: Action) -> str:
    """The decision field ``action`` decides."""
    match action:
        case Suppress():
            return "suppress"
        case SetField():
            return action.name
        case Route():
            return action.kind.value
        case Label():
            return f"labels.{action.key}"
        case PageVia():
            return DELIVERY
        case Quiet():
            return "quiet"
        case LevelBehaviour():
            return "level"


# ── Scopes ───────────────────────────────────────────────────────────────────


class Scope(Enum):
    """Where a rule set lives. A narrower scope's decision overrides a wider
    one's, unless the wider rule that made it is ``locked``."""

    BUILTIN = "builtin"
    SETTINGS = "service_settings"
    """A service's own settings (``urgency_rule``, its timeouts, its
    resolution rule) as the rules they are: above the built-in rules, under
    every rule anyone wrote."""
    ORGANIZATION = "organization"
    TEAM = "team"
    SERVICE = "service"
    USER = "user"


SCOPE_ORDER: tuple[Scope, ...] = tuple(Scope)
"""Widest first."""

SCOPE_RANK: frozendict[Scope, int] = frozendict(
    {s: i for i, s in enumerate(SCOPE_ORDER)}
)

SCOPE_STAGES: frozendict[Scope, frozenset[Stage]] = frozendict(
    {
        Scope.BUILTIN: frozenset(Stage),
        Scope.SETTINGS: frozenset({Stage.EVENT, Stage.INCIDENT}),
        Scope.ORGANIZATION: frozenset(Stage),
        Scope.TEAM: frozenset(Stage),
        Scope.SERVICE: frozenset(Stage),
        Scope.USER: frozenset({Stage.PAGE}),
    }
)
"""A person's own rules are about how they are paged, nothing else."""


for _cls in (FieldSpec, Family, SetSpec):
    pin_class(_cls)
del _cls

__all__ = [
    "ACTIONS",
    "DELIVERY",
    "FAMILIES",
    "FIELDS",
    "PRIORITY_MAX",
    "PRIORITY_MIN",
    "ROUTE_KINDS",
    "SCOPE_ORDER",
    "SCOPE_RANK",
    "SCOPE_STAGES",
    "SETTABLE",
    "Family",
    "FieldSpec",
    "FieldType",
    "Scope",
    "SetSpec",
    "ValueKind",
    "decision_of",
    "field_names",
    "field_spec",
]
