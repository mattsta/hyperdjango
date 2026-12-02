"""What a rule set WOULD do: simulation and backtest (plan D23, row F8).

Both take a CANDIDATE for one scope — a text, else that scope's draft, else
its current version — and put it in place of that scope's current version,
the other scopes as they are in force now. A candidate that does not check
(``store.check_text``, against the organization's names and the wider
scopes' locks) is refused with its error findings, positioned.

* :func:`simulate` decides one stated input at one stage with the
  candidate, every step shown (``rules.explain``): facts are plain JSON
  scalars by field name (a string, a number, true/false, null);
* :func:`backtest` replays the EVENT stage over the organization's most
  recent stored events (a service's own, for a service's rules; its team's
  services', for a team's), deciding each with the rules in force and with
  the candidate, and reports every event whose decision would change, field
  by field. It replays what an event states, as it stated it (a service's
  name as it is now); the incident and page stages depend on what happened
  next and are not replayed.
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.exceptions import register_exception_status
from hyperdjango.expressions import Q
from hyperdjango.immortal import pin_class
from hyperdjango.orgs import require_org_id
from hyperdjango.orgs.roster import active_members
from hyperdjango.types import JSONObject, JSONValue
from services.hyperpager.decide import (
    ServiceView,
    event_facts,
    service_defaults_text,
    service_view,
)
from services.hyperpager.models.catalog import PagerService
from services.hyperpager.models.events import PagerEvent
from services.hyperpager.models.rules import RuleScope, RuleVersion
from services.hyperpager.rules import held
from services.hyperpager.rules.catalog import Scope
from services.hyperpager.rules.check import Level
from services.hyperpager.rules.evaluate import DecisionValue, PageStep
from services.hyperpager.rules.explain import (
    Explanation,
    Source,
    explain,
    explanation_json,
    redact_person,
)
from services.hyperpager.rules.model import (
    FIELD_PARTS_MAX,
    IDENT_MAX,
    STRING_MAX,
    Document,
    Stage,
)
from services.hyperpager.rules.parse import RuleError, parse
from services.hyperpager.rules.semantics import Fact
from services.hyperpager.rules.store import (
    RulesNotFound,
    RulesRefused,
    ScopeKey,
    check_text,
    current,
    draft_of,
)

BACKTEST_EVENTS_MAX = 1000
"""The most stored events one backtest replays."""

_SCOPE_OF: frozendict[RuleScope, Scope] = frozendict(
    {
        RuleScope.ORGANIZATION: Scope.ORGANIZATION,
        RuleScope.TEAM: Scope.TEAM,
        RuleScope.SERVICE: Scope.SERVICE,
        RuleScope.USER: Scope.USER,
    }
)


class SimulationRefused(ValueError):
    """A simulation or backtest that cannot be run as asked (400)."""


register_exception_status(SimulationRefused, 400, safe_detail=True)


@dataclass(frozen=True, slots=True)
class Candidate:
    """The rule set tried in place of ``key``'s current version: its text,
    and where it came from (``text`` — given; ``draft``; ``current``)."""

    key: ScopeKey
    text: str
    origin: str
    document: Document


FACT_NAME_MAX = FIELD_PARTS_MAX * (IDENT_MAX + 1)
"""The longest field name a fact may have (``FIELD_PARTS_MAX`` parts)."""


def fact_of(name: str, value: JSONValue) -> Fact:
    """A stated input's value as the fact it is (a number exactly), its name
    and text bounded as a rule's are."""
    if not 1 <= len(name) <= FACT_NAME_MAX:
        raise SimulationRefused(f"a fact's name is 1 to {FACT_NAME_MAX} characters")
    if isinstance(value, str) and len(value) > STRING_MAX:
        raise SimulationRefused(f"fact {name}: text is at most {STRING_MAX} characters")
    match value:
        case bool() | str() | None:
            return value
        case int():
            return Decimal(value)
        case float() if value == value and value not in (float("inf"), float("-inf")):
            return Decimal(repr(value))
        case _:
            raise SimulationRefused(
                f"fact {name}: a string, a finite number, true, false or null — not {value!r}"
            )


async def candidate(key: ScopeKey, text: str | None, db: Database) -> Candidate:
    """``text`` (else the key's draft, else its current version), checked."""
    origin = "text"
    if text is None:
        draft = await draft_of(key, db)
        if draft is not None:
            text, origin = draft.text, "draft"
        else:
            held_version = await current(key, db)
            if held_version is None:
                raise SimulationRefused(
                    f"{key.describe()} have no text, draft or version to try"
                )
            text, origin = held_version.text, "current"
    result = await check_text(key, text, db)
    if not result.ok or result.document is None:
        errors = tuple(f for f in result.findings if f.level is Level.ERROR)
        raise RulesRefused(
            f"{key.describe()} do not check: {len(errors)} error(s)", errors
        )
    return Candidate(key, text, origin, result.document)


def _document(text: str) -> Document | None:
    try:
        return parse(text)
    except RuleError:
        return None


async def _sources(
    found: Candidate,
    view: ServiceView | None,
    user_id: int | None,
    stage: Stage,
    at: datetime,
    db: Database,
) -> list[Source]:
    """The rule sets a decision at ``stage`` consults, widest first, with the
    candidate in its scope's place."""
    sources = [Source(Scope.BUILTIN, 0, 0, held.BUILTIN_TEXT, held.BUILTIN)]
    keys: list[tuple[RuleScope, int]] = [(RuleScope.ORGANIZATION, 0)]
    if view is not None:
        settings = service_defaults_text(view.service)
        sources.append(Source(Scope.SETTINGS, 0, 0, settings, _document(settings)))
        if view.service.team_id is not None:
            keys.append((RuleScope.TEAM, view.service.team_id))
        keys.append((RuleScope.SERVICE, view.service.id))
    if user_id is not None and stage is Stage.PAGE:
        keys.append((RuleScope.USER, user_id))
    if (found.key.scope, found.key.scope_id) not in keys:
        raise SimulationRefused(
            f"{found.key.describe()} take no part in a {stage.value} decision of this "
            "service and person (name the service, and the person for the page stage)"
        )
    scopes = Q(scope=keys[0][0], scope_id=keys[0][1])
    for scope, scope_id in keys[1:]:
        scopes |= Q(scope=scope, scope_id=scope_id)
    rows = {
        (r.scope, r.scope_id): r
        for r in await RuleVersion.objects.using(db).filter(scopes).current(at).all()
    }
    for scope, scope_id in keys:
        if (scope, scope_id) == (found.key.scope, found.key.scope_id):
            sources.append(Source(_SCOPE_OF[scope], 0, 0, found.text, found.document))
            continue
        row = rows.get((scope, scope_id))
        if row is not None:
            sources.append(
                Source(
                    _SCOPE_OF[scope], row.version, row.id, row.text, _document(row.text)
                )
            )
    return sources


async def _view(service_id: int | None, db: Database) -> ServiceView | None:
    if service_id is None:
        return None
    view = await service_view(service_id, db)
    if view is None:
        raise RulesNotFound(f"no service {service_id}")
    return view


async def simulate(
    key: ScopeKey,
    *,
    stage: Stage,
    facts: dict[str, JSONValue],
    text: str | None = None,
    service_id: int | None = None,
    user_id: int | None = None,
    viewer_id: int | None = None,
    at: datetime | None = None,
    db: Database,
) -> JSONObject:
    """The decision the candidate for ``key`` would make at ``stage`` for
    ``facts`` (on ``service_id``, for ``user_id`` — an active member), at
    ``at`` (now). A person's own rules are theirs to read: when ``user_id``
    is not ``viewer_id`` the explanation says what their rules decided, not
    what their rules say."""
    if user_id is not None and not await active_members(
        db, require_org_id(), [user_id]
    ):
        raise RulesNotFound(f"no member {user_id}")
    found = await candidate(key, text, db)
    when = at if at is not None else utc_now()
    view = await _view(service_id, db)
    sources = await _sources(found, view, user_id, stage, when, db)
    stated = {name: fact_of(name, value) for name, value in facts.items()}
    explained = explanation_json(explain(sources, stage, stated, when))
    if user_id is not None and user_id != viewer_id:
        redact_person(explained)
    return {
        "candidate": {
            "scope": key.scope.value,
            "scope_id": key.scope_id,
            "origin": found.origin,
        },
        **explained,
    }


def _plain(value: DecisionValue | None) -> JSONValue:
    if isinstance(value, tuple):
        return [[s.channel, s.after_seconds] for s in value if isinstance(s, PageStep)]
    return value


def _changes(before: Explanation, after: Explanation) -> dict[str, JSONValue]:
    old, new = before.decided(), after.decided()
    return {
        name: {"before": _plain(old.get(name)), "after": _plain(new.get(name))}
        for name in sorted(set(old) | set(new))
        if old.get(name) != new.get(name)
    }


async def _services_of(key: ScopeKey, db: Database) -> list[PagerService]:
    services = PagerService.objects.using(db)
    match key.scope:
        case RuleScope.SERVICE:
            return await services.filter(id=key.scope_id).all()
        case RuleScope.TEAM:
            return await services.filter(team_id=key.scope_id).all()
        case RuleScope.ORGANIZATION:
            return await services.all()
        case RuleScope.USER:
            raise SimulationRefused(
                "a person's rules decide pages, which a backtest does not replay"
            )


async def backtest(
    key: ScopeKey, *, text: str | None = None, limit: int = 200, db: Database
) -> JSONObject:
    """Replay the event stage of the most recent ``limit`` stored events the
    candidate for ``key`` would decide; every event whose decision changes."""
    if not 1 <= limit <= BACKTEST_EVENTS_MAX:
        raise SimulationRefused(f"limit is 1 to {BACKTEST_EVENTS_MAX}")
    found = await candidate(key, text, db)
    services = {s.id: s for s in await _services_of(key, db)}
    events = (
        await PagerEvent.objects.using(db)
        # An event routed away was decided with its key's service's rules:
        # it is that service's to replay.
        .filter(
            Q(service_id__in=list(services), routed_from_service_id=None)
            | Q(routed_from_service_id__in=list(services))
        )
        .order_by("-received_at", "-id")
        .limit(limit)
        .all()
        if services
        else []
    )
    now = utc_now()
    changed: list[JSONValue] = []
    views: dict[int, ServiceView] = {}
    sources_now: dict[int, tuple[list[Source], list[Source]]] = {}
    for event in events:
        # The service whose rules decided it: its key's.
        decider = event.routed_from_service_id or event.service_id
        view = views.get(decider)
        if view is None:
            view = await _view(decider, db)
            assert view is not None
            views[decider] = view
        pair = sources_now.get(decider)
        if pair is None:
            tried = await _sources(found, view, None, Stage.EVENT, now, db)
            in_force = await _in_force(view, now, db)
            pair = sources_now[decider] = (in_force, tried)
        facts = event_facts(
            event,
            view.service,
            view.team_name,
            in_maintenance=event.maintenance_window_id is not None,
        )
        before = explain(pair[0], Stage.EVENT, facts, event.received_at)
        after = explain(pair[1], Stage.EVENT, facts, event.received_at)
        diff = _changes(before, after)
        if diff:
            changed.append(
                {
                    "event_id": event.id,
                    "service_id": decider,
                    "dedup_key": event.dedup_key,
                    "received_at": event.received_at.isoformat(),
                    "changes": diff,
                }
            )
    return {
        "candidate": {
            "scope": key.scope.value,
            "scope_id": key.scope_id,
            "origin": found.origin,
        },
        "replayed": len(events),
        "changed": len(changed),
        "events": changed,
    }


async def _in_force(view: ServiceView, at: datetime, db: Database) -> list[Source]:
    """The event-stage rule sets in force for the service now."""
    service = view.service
    settings = service_defaults_text(service)
    sources = [
        Source(Scope.BUILTIN, 0, 0, held.BUILTIN_TEXT, held.BUILTIN),
        Source(Scope.SETTINGS, 0, 0, settings, _document(settings)),
    ]
    keys = [(RuleScope.ORGANIZATION, 0)]
    if service.team_id is not None:
        keys.append((RuleScope.TEAM, service.team_id))
    keys.append((RuleScope.SERVICE, service.id))
    for scope, scope_id in keys:
        row = await current(ScopeKey(scope, scope_id), db, at)
        if row is not None:
            sources.append(
                Source(
                    _SCOPE_OF[scope], row.version, row.id, row.text, _document(row.text)
                )
            )
    return sources


pin_class(Candidate)

__all__ = [
    "BACKTEST_EVENTS_MAX",
    "Candidate",
    "SimulationRefused",
    "backtest",
    "candidate",
    "fact_of",
    "simulate",
]
