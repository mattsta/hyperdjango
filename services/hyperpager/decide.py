"""The pager's decisions, made by its routing rules (plan D23, rows F5/F6).

The one bridge between HyperPager's rows and :mod:`services.hyperpager.rules`:
it states what a row is as FACTS, asks the chain of programs that applies
(``rules.held.chain``) and turns what they decided back into the pager's
types, with the TRACE every decision is recorded with (row F7 explains from
it).

* :func:`decide_event` — at ingest, for one event: suppressed or not, its
  severity, urgency, priority and labels, and the service it is routed to;
* :func:`decide_incident` — when an incident opens or triggers again: its
  urgency and priority (when the incident stage overrides the event's), its
  ack timeout, auto-resolve, resolution and escalation policy;
* :func:`decide_page` — for each person an escalation step pages: the
  channels and delays of their messages (else their own page rules), and
  what their quiet hours do (hold / deliver / skip / escalate_through);
* :func:`decide_level` — for a level everyone it reached is quiet and
  escalating through: wait out its timeout, or page the next level now.

What a service's own settings say (``urgency_rule``, ``ack_timeout_minutes``,
``auto_resolve_minutes``, ``resolution_rule``) are DEFAULT RULES of that
service, in their own scope (``Scope.SETTINGS``, just above the built-in
rules: :func:`service_defaults_text`), so an organization, team or service
rule overrides them and a trace names them. A
decision no rule makes keeps the pager's default: no route — the key's
service; no policy route — the service's assigned policy.

A routed name the organization does not have (a service or policy renamed or
deleted since the rule was published) decides nothing for that field: it is
counted in ``hyperdjango_pager_rule_references_missing_total{kind}`` and
logged, and the default stands.
"""

from collections import deque
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from hyperdjango.boundedmap import BoundedMap, ThreadBoundedMap
from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.generations import database_tag
from hyperdjango.immortal import pin_class
from hyperdjango.logging import logger
from hyperdjango.orgs import require_org_id
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.types import JSONObject, JSONValue
from services.hyperpager.config_watch import CONFIG_WATCH
from services.hyperpager.models.catalog import Grouping, PagerService, ResolutionRule
from services.hyperpager.models.chat import ChatChannel, ChatKind
from services.hyperpager.models.escalation import EscalationPolicy
from services.hyperpager.models.events import PagerEvent, Severity
from services.hyperpager.models.incidents import Incident, Urgency
from services.hyperpager.models.maintenance import MaintenanceWindow
from services.hyperpager.models.runbooks import RunbookAction
from services.hyperpager.models.status import StatusComponent
from services.hyperpager.models.teams import Team
from services.hyperpager.rules import held
from services.hyperpager.rules.catalog import DELIVERY
from services.hyperpager.rules.evaluate import (
    Decision,
    DecisionValue,
    PageStep,
    evaluate,
)
from services.hyperpager.rules.model import FIELD_PARTS_MAX, LevelMode, QuietMode, Stage
from services.hyperpager.rules.semantics import Fact, facts_to_json

DETAIL_FACTS_MAX = 512
DETAIL_VISITS_MAX = 4 * DETAIL_FACTS_MAX
"""The most entries of a body's details one walk visits, whatever they are."""
"""The most ``event.details.*`` facts one event states to the rules (a
payload's deeper or wider details are not facts)."""

_DETAIL_DEPTH_MAX = FIELD_PARTS_MAX - 2

_missing_total = _tel_metrics.CounterVec(
    "hyperdjango_pager_rule_references_missing_total",
    "A routing rule routed to a service or policy the organization no longer "
    "has; the default stood.",
    label_names=("kind",),
)


@dataclass(frozen=True, slots=True)
class EventDecision:
    severity: Severity | None
    urgency: Urgency | None
    priority: int | None
    labels: frozendict[str, str]
    suppressed: bool
    service_id: int
    """The service the event belongs to: the key's, or the one a rule
    routed it to."""
    trace: JSONObject
    grouping: Grouping | None = None
    """How an alert it opens is grouped (None: the alert's service's
    setting, row C12)."""
    grouping_window_seconds: int | None = None


@dataclass(frozen=True, slots=True)
class IncidentDecision:
    urgency: Urgency | None
    """None: the incident stage left it to the event's."""
    priority: int | None
    ack_timeout_seconds: int
    auto_resolve_seconds: int
    resolution: ResolutionRule
    policy_id: int | None
    trace: JSONObject


# ── Service settings as default rules ───────────────────────────────────────


def service_defaults_text(service: PagerService) -> str:
    """The rules a service's own settings are."""
    lines = ["on event:"]
    match service.urgency_rule.value:
        case "by_severity":
            lines.append(
                "  service_urgency: when event.severity in [critical, error] then set urgency high"
            )
            lines.append("  service_urgency_low: when always then set urgency low")
        case value:
            lines.append(f"  service_urgency: when always then set urgency {value}")
    lines.append("on incident:")
    lines.append(
        "  service_settings: when always then "
        f"set ack_timeout {service.ack_timeout_minutes}m, "
        f"set auto_resolve {service.auto_resolve_minutes}m, "
        f"set resolution {service.resolution_rule.value}"
    )
    return "\n".join(lines) + "\n"


# ── Facts ────────────────────────────────────────────────────────────────────


def _detail_fact(value: JSONValue) -> Fact | None:
    match value:
        case bool() | str() | None:
            return value
        case int():
            return Decimal(value)
        case float() if value == value and value not in (float("inf"), float("-inf")):
            return Decimal(repr(value))
        case _:
            return None


def detail_facts(details: dict[str, JSONValue], out: dict[str, Fact]) -> None:
    """``event.details.<path>`` for each scalar of ``details``, breadth
    first, at most :data:`DETAIL_FACTS_MAX` facts and :data:`_DETAIL_DEPTH_MAX`
    deep. A list or a too-deep object is not a fact; an object is its
    members.

    Every entry the walk visits — a scalar, an object, a list, a key that is
    skipped — counts against :data:`DETAIL_VISITS_MAX`, so a body of ten
    thousand empty objects stops at the bound instead of walking them all; the
    queue is a deque (a list's ``pop(0)`` made a wide body quadratic)."""
    pending: deque[tuple[str, dict[str, JSONValue], int]] = deque(
        [("event.details", details, 1)]
    )
    facts = 0
    visits = 0
    while pending:
        prefix, members, depth = pending.popleft()
        for key, value in members.items():
            visits += 1
            if facts >= DETAIL_FACTS_MAX or visits > DETAIL_VISITS_MAX:
                return
            if not key or "." in key:
                continue
            name = f"{prefix}.{key}"
            if isinstance(value, dict):
                if depth < _DETAIL_DEPTH_MAX:
                    pending.append((name, value, depth + 1))
                continue
            fact = _detail_fact(value)
            if fact is not None or value is None:
                out[name] = fact
                facts += 1


def _text(out: dict[str, Fact], name: str, value: str) -> None:
    # A text field the source left empty is absent: `exists` asks whether
    # it was sent.
    if value:
        out[name] = value


def _service_facts(service: PagerService, team_name: str | None) -> dict[str, Fact]:
    facts: dict[str, Fact] = {"service.name": service.name}
    if team_name is not None:
        facts["team.name"] = team_name
    return facts


def event_facts(
    row: PagerEvent,
    service: PagerService,
    team_name: str | None,
    *,
    in_maintenance: bool = False,
) -> dict[str, Fact]:
    """What an event states to the rules."""
    facts = _service_facts(service, team_name)
    facts["service.in_maintenance"] = in_maintenance
    facts["event.action"] = row.action.value
    facts["event.dedup_key"] = row.dedup_key
    facts["event.hops"] = Decimal(len(row.origin))
    if row.stated_severity is not None:
        facts["event.severity"] = row.stated_severity.value
    _text(facts, "event.summary", row.summary)
    _text(facts, "event.source", row.source)
    _text(facts, "event.component", row.component)
    _text(facts, "event.group", row.group)
    _text(facts, "event.class", row.event_class)
    detail_facts(row.custom_details, facts)
    return facts


def incident_facts(
    incident: Incident,
    event: PagerEvent | None,
    service: PagerService,
    team_name: str | None,
    *,
    in_maintenance: bool = False,
) -> dict[str, Fact]:
    """What an incident states to the rules (and the event that opened or
    triggered it, when one did)."""
    facts = (
        event_facts(event, service, team_name, in_maintenance=in_maintenance)
        if event is not None
        else _service_facts(service, team_name)
    )
    facts["service.in_maintenance"] = in_maintenance
    _text(facts, "incident.title", incident.title)
    facts["incident.urgency"] = incident.urgency.value
    if incident.priority is not None:
        facts["incident.priority"] = Decimal(incident.priority)
    facts["incident.triggers"] = Decimal(incident.triggers)
    facts["incident.alert_count"] = Decimal(incident.alert_count)
    for key, value in incident.labels.items():
        facts[f"labels.{key}"] = value
    return facts


# ── Traces ───────────────────────────────────────────────────────────────────


def _value_json(value: DecisionValue) -> JSONValue:
    match value:
        case tuple():
            return [
                [step.channel, step.after_seconds]
                for step in value
                if isinstance(step, PageStep)
            ]
        case _:
            return value


DETAILS_PREFIX = "event.details."
"""Facts a trace does not repeat: the event row keeps its custom details."""


def trace_json(
    decision: Decision,
    chain: held.Chain,
    at: datetime,
    settings: str,
    facts: dict[str, Fact],
    event_id: int | None = None,
) -> JSONObject:
    """What a decision is recorded with — enough to explain it later with
    the rules it was made with (``services.hyperpager.explain``):

    * when, and the programs in force: each one's scope, version and stored
      version row (0: the built-in rules, whose digest is ``builtin``, or
      the service's settings, whose rules are ``settings``), and the stored
      versions skipped as unusable;
    * the facts it was decided on (``facts_to_json``), but for the event's
      custom details, which the event row ``event_id`` keeps;
    * each decided field's value, and the rule that decided it."""
    return {
        "stage": decision.stage.value,
        "at": at.isoformat(),
        "versions": [
            {"scope": p.scope.value, "version": p.version, "row_id": p.row_id}
            for p in chain.programs
        ],
        "builtin": held.BUILTIN_DIGEST,
        "settings": settings,
        "skipped": list(chain.skipped),
        "event_id": event_id,
        "facts": facts_to_json(
            {k: v for k, v in facts.items() if not k.startswith(DETAILS_PREFIX)}
        ),
        "decided": {
            name: {
                "value": _value_json(found.value),
                "scope": found.rule.scope.value,
                "version": found.rule.version,
                "rule": found.rule.index,
                "label": found.rule.label,
                "line": found.rule.line,
                "locked": found.locked,
            }
            for name, found in sorted(decision.decided.items())
        },
    }


# ── Deciding ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class RunbookTarget:
    """An enabled runbook action of a service, as its calls are placed: no
    secret (each attempt reads it when it signs)."""

    id: int
    url: str
    event_types: frozenset[str]


@dataclass(frozen=True, slots=True)
class ChatTarget:
    """An enabled chat channel of a service, as its posts are placed: no
    URL (the channel's credential; each attempt reads it, row C13)."""

    id: int
    kind: ChatKind
    host: str
    event_types: frozenset[str]


@dataclass(frozen=True, slots=True)
class MaintenanceSpan:
    """A maintenance window of a service, as decisions read it."""

    id: int
    starts_at: datetime
    ends_at: datetime
    pass_severities: frozenset[str]


@dataclass(frozen=True, slots=True)
class ServiceView:
    """A service, its team's name and its enabled runbook actions, read
    together: what a decision about one of its events or incidents states,
    and where its incidents' moves are called out to (row C4)."""

    service: PagerService
    team_name: str | None
    runbooks: tuple[RunbookTarget, ...] = ()
    windows: tuple[MaintenanceSpan, ...] = ()
    """Its maintenance windows not yet over when the view was read."""
    chats: tuple[ChatTarget, ...] = ()
    """Its enabled chat channels (row C13)."""
    status_components: tuple[int, ...] = ()
    """The status-page components that show it (row C19)."""

    def window_at(self, at: datetime) -> MaintenanceSpan | None:
        """The maintenance window covering ``at``, if any (the earliest)."""
        for span in self.windows:
            if span.starts_at <= at < span.ends_at:
                return span
        return None


@dataclass(frozen=True, slots=True)
class _HeldView:
    generation: int
    view: ServiceView


WINDOWS_PER_VIEW = 64
"""A service's maintenance windows a view holds (the writer bounds how many
a service may have open)."""

VIEWS_PER_THREAD = 1024
"""Service views one thread holds; past it the view held longest gives way
and is read again when it is next asked for."""

WARNED_PER_THREAD = 1024
"""Missing route names one thread remembers having logged (the oldest is
forgotten first, and logged again if it recurs)."""

_VIEWS = ThreadBoundedMap[tuple[str, int, int], _HeldView](
    "hyperpager.service_views", VIEWS_PER_THREAD
)
_WARNED = ThreadBoundedMap[tuple[int, str, str], bool](
    "hyperpager.missing_routes_warned", WARNED_PER_THREAD
)


def _warned() -> BoundedMap[tuple[int, str, str], bool]:
    return _WARNED.mine()


def _views() -> BoundedMap[tuple[str, int, int], _HeldView]:
    return _VIEWS.mine()


async def service_view(service_id: int, db: Database) -> ServiceView | None:
    """The service and its team's name (None: no such service in the acting
    organization). Held per thread at the organization's configuration
    generation (``config_watch``): read again, in one query, only when a
    catalog write or a publish moved it."""
    tenant_id = require_org_id()
    generation = await CONFIG_WATCH.current(db, tenant_id)
    views = _views()
    key = (database_tag(db), tenant_id, service_id)
    held_view = views.get(key)
    if held_view is not None and held_view.generation == generation:
        return held_view.view
    found = (
        await PagerService.objects.using(db)
        .join_related(team="team_id")
        .filter(id=service_id)
        .first()
    )
    if found is None:
        return None
    # join_related attaches the team row under the alias it was asked for.
    team: Team | None = found.team
    actions = (
        await RunbookAction.objects.using(db)
        .filter(service_id=service_id, enabled=True)
        .only("id", "url", "event_types")
        .order_by("id")
        .all()
    )
    windows = (
        await MaintenanceWindow.objects.using(db)
        .filter(service_id=service_id, ends_at__gt=utc_now())
        .order_by("starts_at", "id")
        .limit(WINDOWS_PER_VIEW)
        .all()
    )
    channels = (
        await ChatChannel.objects.using(db)
        .filter(service_id=service_id, enabled=True)
        .only("id", "kind", "host", "event_types")
        .order_by("id")
        .all()
    )
    components = (
        await StatusComponent.objects.using(db)
        .filter(service_id=service_id)
        .order_by("id")
        .values_list("id", flat=True)
        .all()
    )
    view = ServiceView(
        found,
        None if team is None else team.name,
        tuple(RunbookTarget(a.id, a.url, frozenset(a.event_types)) for a in actions),
        tuple(
            MaintenanceSpan(w.id, w.starts_at, w.ends_at, frozenset(w.pass_severities))
            for w in windows
        ),
        tuple(
            ChatTarget(c.id, c.kind, c.host, frozenset(c.event_types)) for c in channels
        ),
        tuple(components),
    )
    views[key] = _HeldView(generation, view)
    return view


async def _programs(
    stage: Stage, service: PagerService, at: datetime, db: Database
) -> tuple[held.Chain, str]:
    """The chain for ``stage`` with the service's settings as their own scope
    right after the built-in rules; and the rules the settings are."""
    found = await held.chain(
        stage, team_id=service.team_id, service_id=service.id, at=at, db=db
    )
    text = service_defaults_text(service)
    settings = held.defaults_program(service.id, text, stage)
    programs = (found.programs[0], settings, *found.programs[1:])
    return held.Chain(stage, programs, found.skipped), text


async def _named(
    model: type[PagerService] | type[EscalationPolicy],
    kind: str,
    name: str,
    db: Database,
) -> int | None:
    found = (
        await model.objects.using(db)
        .filter(name=name)
        .values_list("id", flat=True)
        .first()
    )
    if found is None:
        _missing_total.inc_tuple((kind,))
        # Every event a rule routes this way counts; the log says so once
        # per thread per name, not once per event of a busy source.
        warned = _warned()
        key = (require_org_id(), kind, name)
        if key not in warned:
            warned[key] = True
            logger.warning(
                "a routing rule routes to {kind} {name!r}, which this organization "
                "does not have (counted in hyperdjango_pager_rule_references_missing_total)",
                kind=kind,
                name=name,
            )
    return found


def _str(decision: Decision, name: str) -> str | None:
    value = decision.value(name)
    return value if isinstance(value, str) else None


def _int(decision: Decision, name: str) -> int | None:
    value = decision.value(name)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


async def decide_event(
    row: PagerEvent, view: ServiceView, *, at: datetime, db: Database
) -> EventDecision:
    """What the event-stage rules decide about ``row`` (on ``view``'s
    service, its key's) at ``at``."""
    service = view.service
    chain, settings = await _programs(Stage.EVENT, service, at, db)
    facts = event_facts(
        row, service, view.team_name, in_maintenance=view.window_at(at) is not None
    )
    decision = evaluate(chain.programs, facts, at)
    severity = _str(decision, "severity")
    urgency = _str(decision, "urgency")
    routed = _str(decision, "service")
    grouping = _str(decision, "grouping")
    service_id = service.id
    if routed is not None and routed != service.name:
        found = await _named(PagerService, "service", routed, db)
        service_id = found if found is not None else service.id
    labels = frozendict(
        {
            name.removeprefix("labels."): value
            for name in decision.decided
            if name.startswith("labels.")
            and isinstance(value := decision.value(name), str)
        }
    )
    return EventDecision(
        severity=row.stated_severity if severity is None else Severity(severity),
        urgency=None if urgency is None else Urgency(urgency),
        priority=_int(decision, "priority"),
        labels=labels,
        suppressed=decision.value("suppress") is True,
        service_id=service_id,
        trace=trace_json(decision, chain, at, settings, facts),
        grouping=None if grouping is None else Grouping(grouping),
        grouping_window_seconds=_int(decision, "grouping_window"),
    )


async def decide_incident(
    incident: Incident,
    event: PagerEvent | None,
    view: ServiceView,
    *,
    at: datetime,
    db: Database,
) -> IncidentDecision:
    """What the incident-stage rules decide for ``incident`` as it opens or
    triggers again (``event``: the one that did it, when one did)."""
    service = view.service
    chain, settings = await _programs(Stage.INCIDENT, service, at, db)
    facts = incident_facts(
        incident,
        event,
        service,
        view.team_name,
        in_maintenance=view.window_at(at) is not None,
    )
    decision = evaluate(chain.programs, facts, at)
    urgency = _str(decision, "urgency")
    ack = _int(decision, "ack_timeout")
    auto = _int(decision, "auto_resolve")
    resolution = _str(decision, "resolution")
    assert ack is not None and auto is not None and resolution is not None, (
        "the service's default rules decide every incident setting"
    )
    policy_id = service.escalation_policy_id
    routed = _str(decision, "policy")
    if routed is not None:
        found = await _named(EscalationPolicy, "policy", routed, db)
        policy_id = found if found is not None else policy_id
    return IncidentDecision(
        urgency=None if urgency is None else Urgency(urgency),
        priority=_int(decision, "priority"),
        ack_timeout_seconds=ack,
        auto_resolve_seconds=auto,
        resolution=ResolutionRule(resolution),
        policy_id=policy_id,
        trace=trace_json(
            decision, chain, at, settings, facts, None if event is None else event.id
        ),
    )


@dataclass(frozen=True, slots=True)
class PageDecision:
    """How one person is paged: the delivery the rules decided (None: their
    own page rules decide) and what their quiet hours do to it."""

    delivery: tuple[PageStep, ...] | None
    quiet: QuietMode
    trace: JSONObject


@dataclass(frozen=True, slots=True)
class LevelDecision:
    mode: LevelMode
    trace: JSONObject


async def decide_page(
    incident: Incident,
    level: int,
    username: str,
    quiet: bool,
    view: ServiceView,
    *,
    user_id: int,
    at: datetime,
    db: Database,
) -> PageDecision:
    """What the page-stage rules decide for paging ``user_id`` (``username``,
    ``quiet``: inside their quiet hours at ``at``) about ``incident`` at
    escalation level ``level``."""
    service = view.service
    found = await held.chain(
        Stage.PAGE,
        team_id=service.team_id,
        service_id=service.id,
        user_id=user_id,
        at=at,
        db=db,
    )
    facts = incident_facts(
        incident,
        None,
        service,
        view.team_name,
        in_maintenance=view.window_at(at) is not None,
    )
    facts["level.number"] = Decimal(level)
    facts["recipient.quiet"] = quiet
    facts["recipient.username"] = username
    decision = evaluate(found.programs, facts, at)
    steps = decision.value(DELIVERY)
    mode = _str(decision, "quiet")
    assert mode is not None, "the built-in rules decide every page's quiet mode"
    return PageDecision(
        delivery=steps if isinstance(steps, tuple) else None,
        quiet=QuietMode(mode),
        trace=trace_json(decision, found, at, "", facts),
    )


async def decide_level(
    incident: Incident, level: int, view: ServiceView, *, at: datetime, db: Database
) -> LevelDecision:
    """What the level-stage rules decide for escalation level ``level`` of
    ``incident`` when everyone it reached is quiet and escalating through."""
    service = view.service
    found = await held.chain(
        Stage.LEVEL, team_id=service.team_id, service_id=service.id, at=at, db=db
    )
    facts = incident_facts(
        incident,
        None,
        service,
        view.team_name,
        in_maintenance=view.window_at(at) is not None,
    )
    facts["level.number"] = Decimal(level)
    decision = evaluate(found.programs, facts, at)
    mode = _str(decision, "level")
    assert mode is not None, "the built-in rules decide every level's mode"
    return LevelDecision(LevelMode(mode), trace_json(decision, found, at, "", facts))


for _cls in (
    ChatTarget,
    EventDecision,
    IncidentDecision,
    MaintenanceSpan,
    RunbookTarget,
    ServiceView,
    _HeldView,
    PageDecision,
    LevelDecision,
):
    pin_class(_cls)
del _cls

__all__ = [
    "DETAIL_FACTS_MAX",
    "EventDecision",
    "IncidentDecision",
    "LevelDecision",
    "PageDecision",
    "ServiceView",
    "decide_event",
    "decide_level",
    "decide_page",
    "decide_incident",
    "event_facts",
    "incident_facts",
    "service_defaults_text",
    "service_view",
    "trace_json",
]
