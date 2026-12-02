"""HyperPager's routing-rule commands (plan D23, row F8).

Registered with the platform's command registry (``hyperdjango.commands``);
``HYPER_COMMANDS=services.hyperpager.commands`` makes them ``hyper`` verbs:

    hyper pager-rules-check --file org.rules --scope organization
    hyper pager-rules-simulate --file org.rules --stage event --facts input.json
    hyper pager-rules-backtest --org acme --scope service --id 3 --file svc.rules

* ``check`` reads a rule file offline (no database: references are not
  resolved) and prints every finding, ``line:column: level: message``; any
  error fails the command;
* ``simulate`` decides the facts in a JSON file (``{"event.severity":
  "critical", …}``) with the built-in rules and the file as the given scope,
  offline, and prints the explanation as JSON;
* ``backtest`` replays the event stage of an organization's recent stored
  events with the file as the scope's candidate (``services.hyperpager.
  simulate.backtest``) and prints every event whose decision would change.

The operator's verbs (row C16), each in one organization (``--org``), each
answering JSON, each through the same functions the HTTP surface runs:

    hyper pager-oncall --org acme --service 3          # who it pages first
    hyper pager-oncall --org acme --schedule 2 --at 2026-12-24T23:00:00+00:00
    hyper pager-page --org acme --service 3 --summary "db down" --severity critical
    hyper pager-ack --org acme --incident 41 --user maya
    hyper pager-resolve --org acme --incident 41 --user maya
    hyper pager-schedule-check --org acme --schedule 2 --days 14
    hyper pager-replay --org acme --service 3 --file storm.json [--preview]
    hyper pager-team-create --org acme --name Platform
    hyper pager-team-add-member --org acme --team 1 --user maya [--role manager]
    hyper pager-service-create --org acme --name db [--team 1]  # then mint its key

* ``page`` opens (or folds into) an alert on the service as HyperPager's
  own source, which pages as any trigger; ``ack`` / ``resolve`` act as the
  named member (``ActorVia.CLI`` — the audit trail says it was a command);
* ``schedule-check`` prints the coverage report and FAILS (exit 1) when the
  schedule has a gap in the horizon — for a CI check of a schedule change;
* ``team-create`` / ``team-add-member`` / ``service-create`` build an
  organization's catalog through the catalog writer (``services.hyperpager.
  catalog``, as ``POST /api/teams``, ``…/members`` and ``/api/services``
  do), so a newly registered organization ingests with no seed;
* ``replay`` sends a fixture through the adapter its ``source`` names —
  ``alertmanager`` or a mapping preset (``events_v2``, ``grafana``,
  ``datadog``, ``cloudwatch``) — and records each body's events at
  ``--start`` (now by default) plus its ``after_seconds``: ``{"source":
  …, "events": [{"after_seconds": 0, "body": {…}}, …]}``; ``--preview``
  prints the mapped events and records nothing.
"""

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated

from hyperdjango.audit import Actor, ActorVia
from hyperdjango.auth.user import User
from hyperdjango.clock import utc_now
from hyperdjango.commands import Option, command, echo_json
from hyperdjango.orgs import Organization, org_context
from hyperdjango.orgs.roster import active_members
from hyperdjango.types import JSONValue
from hyperdjango.validation.core.coercion import format_datetime
from services.hyperpager.alertmanager import NotificationIn, normalize
from services.hyperpager.catalog import add_team_member, create_service, create_team
from services.hyperpager.catalog_api import service_json, team_json
from services.hyperpager.escalation_api import service_on_call
from services.hyperpager.events import (
    EventPayload,
    StatedEvent,
    record_event,
    shown_text,
)
from services.hyperpager.incidents import acknowledge, resolve
from services.hyperpager.incidents_api import incident_json
from services.hyperpager.lookup import on_call
from services.hyperpager.mapping import PRESETS, compile_mapping, event_json, map_events
from services.hyperpager.models.events import (
    SHORT_TEXT_MAX,
    SUMMARY_MAX,
    Alert,
    EventAction,
    PagerEvent,
    Severity,
)
from services.hyperpager.models.rules import RuleScope
from services.hyperpager.models.schedules import COVERAGE_DAYS_MAX
from services.hyperpager.models.teams import TeamRole
from services.hyperpager.oncall import coverage, load_definition
from services.hyperpager.rules import held
from services.hyperpager.rules.catalog import Scope
from services.hyperpager.rules.check import Level
from services.hyperpager.rules.explain import Source, explain, explanation_json
from services.hyperpager.rules.model import Stage
from services.hyperpager.rules.store import RulesRefused, ScopeKey, offline_check
from services.hyperpager.schedule_api import on_call_json, report_json
from services.hyperpager.schedules import instant
from services.hyperpager.simulate import (
    BACKTEST_EVENTS_MAX,
    SimulationRefused,
    backtest,
    fact_of,
)
lazy from services.hyperpager.app import app

REPLAY_ITEMS_MAX = 10_000
"""The most bodies one fixture replays."""
REPLAY_SPAN_MAX_SECONDS = 30 * 24 * 3600
"""The latest a fixture's body may be after its start."""


class PagerCommandRefused(ValueError):
    """A command that cannot do what it was asked, named."""


#: The options the commands share, each with the help ``--help`` prints.
OrgSlug = Annotated[str, Option("The organization's slug (it acts in that one)")]
RuleFile = Annotated[str, Option("Path of the routing-rule file")]
RuleScopeName = Annotated[
    str,
    Option(
        "The scope the file is read as: "
        + ", ".join(s.value for s in Scope if s is not Scope.BUILTIN)
    ),
]
At = Annotated[
    str,
    Option(
        "The instant to decide at, ISO 8601 with an offset "
        "(2026-12-24T23:00:00+00:00); empty: now"
    ),
]
ServiceId = Annotated[int, Option("The service's id (from GET /api/services)")]
OptionalServiceId = Annotated[
    int | None, Option("The service's id (from GET /api/services)")
]
ScheduleId = Annotated[int | None, Option("The schedule's id")]
IncidentId = Annotated[int, Option("The incident's id")]
Username = Annotated[str, Option("The member it acts as (their username)")]


def _when(at: str) -> datetime:
    return utc_now() if not at else instant(datetime.fromisoformat(at), "at")


async def _org(slug: str) -> int:
    found = await Organization.objects.filter(slug=slug).first()
    if found is None:
        raise PagerCommandRefused(f"no organization {slug!r}")
    return found.id


async def _member(org_id: int, username: str) -> Actor:
    user = await User.objects.filter(username=username).first()
    if user is None or not await active_members(app.db, org_id, [user.id]):
        raise PagerCommandRefused(f"{username!r} is not an active member")
    return Actor(user.id, ActorVia.CLI)


def _print(document: JSONValue) -> None:
    echo_json(document)


def _read(path: str) -> str:
    return Path(path).read_text(encoding="utf-8")


@command(name="pager-rules-check", help="Check a routing-rule file offline")
def rules_check(file: RuleFile, scope: RuleScopeName = "organization") -> None:
    result = offline_check(_read(file), Scope(scope))
    for finding in result.findings:
        print(f"{file}:{finding}")
    errors = [f for f in result.findings if f.level is Level.ERROR]
    if errors or result.document is None:
        raise RulesRefused(f"{file}: {len(errors)} error(s)", tuple(errors))
    print(f"{file}: ok ({len(result.findings)} warning(s))")


@command(
    name="pager-rules-simulate", help="Decide a stated input with a rule file, offline"
)
def rules_simulate(
    file: RuleFile,
    facts: Annotated[
        str, Option('Path of a JSON object of facts ({"event.severity": "critical"})')
    ],
    stage: Annotated[
        str, Option("The stage to decide: " + ", ".join(s.value for s in Stage))
    ],
    scope: RuleScopeName = "organization",
    at: At = "",
) -> None:
    text = _read(file)
    result = offline_check(text, Scope(scope))
    if not result.ok or result.document is None:
        raise RulesRefused(
            f"{file} does not check",
            tuple(f for f in result.findings if f.level is Level.ERROR),
        )
    stated = json.loads(_read(facts))
    if not isinstance(stated, dict):
        raise SimulationRefused(f"{facts}: an object of facts by field name")
    when = utc_now() if not at else instant(datetime.fromisoformat(at), "at")
    sources = [
        Source(Scope.BUILTIN, 0, 0, held.BUILTIN_TEXT, held.BUILTIN),
        Source(Scope(scope), 0, 0, text, result.document),
    ]
    found = explain(
        sources, Stage(stage), {k: fact_of(k, v) for k, v in stated.items()}, when
    )
    echo_json(explanation_json(found))


@command(
    name="pager-rules-backtest",
    help="Replay recent events with a rule file as a scope's candidate",
)
async def rules_backtest(
    org: OrgSlug,
    scope: Annotated[
        str,
        Option("The stored scope replaced: " + ", ".join(s.value for s in RuleScope)),
    ],
    id: Annotated[
        int | None,
        Option("The scope's row id (a service's or team's); none for the organization"),
    ] = None,
    file: Annotated[
        str, Option("The candidate rule file; empty: replay with the stored rules")
    ] = "",
    limit: Annotated[
        int, Option("The most recent events replayed", ge=1, le=BACKTEST_EVENTS_MAX)
    ] = 200,
) -> None:
    async with app.lifespan():
        found = await Organization.objects.filter(slug=org).first()
        if found is None:
            raise SimulationRefused(f"no organization {org!r}")
        with org_context(found.id):
            report = await backtest(
                ScopeKey(RuleScope(scope), id or 0),
                text=_read(file) if file else None,
                limit=limit,
                db=app.db,
            )
    echo_json(report)


@command(
    name="pager-oncall",
    help="Who an incident of a service pages first, or who is on call on a schedule",
)
async def oncall(
    org: OrgSlug,
    service: OptionalServiceId = None,
    schedule: ScheduleId = None,
    at: At = "",
) -> None:
    if (service is None) == (schedule is None):
        raise PagerCommandRefused("name --service or --schedule (one of them)")
    when = _when(at)
    async with app.lifespan():
        with org_context(await _org(org)):
            if service is not None:
                _print(await service_on_call(service, when, db=app.db))
                return
            assert schedule is not None  # one of the two, checked above
            answer = await on_call(schedule, when, db=app.db)
            _print(
                {
                    "schedule_id": answer.schedule_id,
                    "version": answer.version,
                    "at": format_datetime(answer.at),
                    "on_call": on_call_json(answer.on_call),
                }
            )


@command(name="pager-page", help="Page a service's on-call by hand")
async def page(
    org: OrgSlug,
    service: ServiceId,
    summary: Annotated[str, Option("What the page says")],
    severity: Annotated[
        str, Option("The event's severity: " + ", ".join(s.value for s in Severity))
    ] = "critical",
    key: Annotated[
        str, Option("A dedup key (a second page with it folds into the alert)")
    ] = "",
    source: Annotated[str, Option("The source the event names")] = "hyper pager-page",
) -> None:
    async with app.lifespan():
        with org_context(await _org(org)):
            row = await record_event(
                None,
                EventAction.TRIGGER,
                dedup_key=key or None,
                payload=EventPayload(
                    summary=shown_text(summary, SUMMARY_MAX),
                    source=shown_text(source, SHORT_TEXT_MAX),
                    severity=Severity(severity),
                ),
                service_id=service,
                db=app.db,
            )
            # The fold writes the event's alert on its stored row: read it.
            stored = await PagerEvent.objects.using(app.db).filter(id=row.id).first()
            alert_id = None if stored is None else stored.alert_id
            alert = (
                None
                if alert_id is None
                else await Alert.objects.using(app.db).filter(id=alert_id).first()
            )
            _print(
                {
                    "event_id": row.id,
                    "dedup_key": row.dedup_key,
                    "alert_id": alert_id,
                    "incident_id": None if alert is None else alert.incident_id,
                    "suppressed": row.suppressed,
                }
            )


async def _move(org: str, incident: int, user: str, *, resolving: bool) -> None:
    async with app.lifespan():
        org_id = await _org(org)
        by = await _member(org_id, user)
        with org_context(org_id):
            moved = await (resolve if resolving else acknowledge)(
                incident, by=by, db=app.db
            )
            _print(incident_json(moved))


@command(name="pager-ack", help="Acknowledge an incident as a member")
async def ack(org: OrgSlug, incident: IncidentId, user: Username) -> None:
    await _move(org, incident, user, resolving=False)


@command(name="pager-resolve", help="Resolve an incident as a member")
async def resolve_incident(org: OrgSlug, incident: IncidentId, user: Username) -> None:
    await _move(org, incident, user, resolving=True)


@command(
    name="pager-schedule-check",
    help="A schedule's coverage over the next days; fails on a gap",
)
async def schedule_check(
    org: OrgSlug,
    schedule: Annotated[int, Option("The schedule's id")],
    days: Annotated[
        int, Option(f"The days ahead checked (1 to {COVERAGE_DAYS_MAX})")
    ] = 14,
) -> None:
    if not 1 <= days <= COVERAGE_DAYS_MAX:
        raise PagerCommandRefused(f"--days is 1 to {COVERAGE_DAYS_MAX}")
    async with app.lifespan():
        with org_context(await _org(org)):
            start = utc_now()
            end = start + timedelta(days=days)
            definition = await load_definition(schedule, start, end, db=app.db)
            report = coverage(definition, start, end)
    _print({"schedule_id": schedule, **report_json(report)})
    if report.gaps:
        raise PagerCommandRefused(
            f"schedule {schedule} has {len(report.gaps)} gap(s) in the next {days} days"
        )


@command(name="pager-team-create", help="Create a team in an organization")
async def team_create(
    org: OrgSlug,
    name: Annotated[str, Option("The team's name (unique in the organization)")],
    description: Annotated[str, Option("What the team is")] = "",
) -> None:
    async with app.lifespan():
        with org_context(await _org(org)):
            _print(
                team_json(await create_team(name, description=description, db=app.db))
            )


@command(
    name="pager-team-add-member",
    help="Put an active member of an organization on one of its teams",
)
async def team_add_member(
    org: OrgSlug,
    team: Annotated[
        int, Option("The team's id (from pager-team-create, GET /api/teams)")
    ],
    user: Annotated[str, Option("The account to put on the team (its username)")],
    role: Annotated[
        str, Option("Their role on it: " + ", ".join(r.value for r in TeamRole))
    ] = TeamRole.MEMBER.value,
) -> None:
    async with app.lifespan():
        org_id = await _org(org)
        account = await User.objects.filter(username=user).first()
        if account is None:
            raise PagerCommandRefused(f"no account {user!r}")
        with org_context(org_id):
            member = await add_team_member(
                team, account.id, role=TeamRole(role), db=app.db
            )
            _print(
                {
                    "team_id": member.team_id,
                    "user_id": member.user_id,
                    "username": account.username,
                    "role": member.role.value,
                }
            )


@command(
    name="pager-service-create",
    help="Create a service in an organization (then mint its integration key)",
)
async def service_create(
    org: OrgSlug,
    name: Annotated[str, Option("The service's name (unique in the organization)")],
    description: Annotated[str, Option("What the service is")] = "",
    team: Annotated[int | None, Option("The team that owns it (its id)")] = None,
) -> None:
    async with app.lifespan():
        with org_context(await _org(org)):
            service = await create_service(
                name, description=description, team_id=team, db=app.db
            )
            _print(service_json(service))


ALERTMANAGER = "alertmanager"


def _checked_source(source: JSONValue) -> str:
    if not isinstance(source, str) or (
        source != ALERTMANAGER and source not in PRESETS
    ):
        raise PagerCommandRefused(
            f"a fixture's source is {ALERTMANAGER} or one of {', '.join(sorted(PRESETS))}"
        )
    return source


def _events_of(source: str, body: JSONValue) -> list[StatedEvent]:
    if source == ALERTMANAGER:
        if not isinstance(body, dict):
            raise PagerCommandRefused("an Alertmanager body is a JSON object")
        return normalize(NotificationIn.model_validate(body))
    return map_events(compile_mapping(PRESETS[source]), body)


@command(name="pager-replay", help="Send a fixture of source payloads through ingest")
async def replay(
    org: OrgSlug,
    service: ServiceId,
    file: Annotated[
        str,
        Option('Path of the fixture: {"source": …, "events": [{after_seconds, body}]}'),
    ],
    start: Annotated[
        str, Option("When the fixture's first body is recorded (ISO 8601); empty: now")
    ] = "",
    preview: Annotated[
        bool, Option("Print the mapped events and record nothing")
    ] = False,
) -> None:
    fixture = json.loads(_read(file))
    if not isinstance(fixture, dict) or not isinstance(fixture.get("events"), list):
        raise PagerCommandRefused(f'{file}: {{"source": …, "events": [...]}}')
    source = _checked_source(fixture.get("source"))
    items = fixture["events"]
    if len(items) > REPLAY_ITEMS_MAX:
        raise PagerCommandRefused(f"a fixture is at most {REPLAY_ITEMS_MAX} bodies")
    t0 = _when(start)
    planned: list[tuple[datetime, StatedEvent]] = []
    for n, item in enumerate(items):
        if not isinstance(item, dict) or "body" not in item:
            raise PagerCommandRefused(f"{file}: events[{n}] is {{after_seconds, body}}")
        after = item.get("after_seconds", 0)
        if not isinstance(after, int) or not 0 <= after <= REPLAY_SPAN_MAX_SECONDS:
            raise PagerCommandRefused(
                f"{file}: events[{n}].after_seconds is 0 to {REPLAY_SPAN_MAX_SECONDS}"
            )
        for stated in _events_of(source, item["body"]):
            planned.append((t0 + timedelta(seconds=after), stated))
    if preview:
        _print(
            [
                {"at": format_datetime(at), **event_json(stated)}
                for at, stated in planned
            ]
        )
        return
    async with app.lifespan():
        with org_context(await _org(org)):
            recorded = []
            for at, stated in planned:
                row = await record_event(
                    None,
                    stated.action,
                    dedup_key=stated.dedup_key,
                    payload=stated.payload,
                    timestamp=stated.timestamp,
                    at=at,
                    service_id=service,
                    db=app.db,
                )
                recorded.append(
                    {
                        "at": format_datetime(at),
                        "action": stated.action.value,
                        "dedup_key": row.dedup_key,
                        "suppressed": row.suppressed,
                    }
                )
    _print({"events": len(recorded), "recorded": recorded})


__all__ = [
    "PagerCommandRefused",
    "ack",
    "oncall",
    "page",
    "replay",
    "resolve_incident",
    "rules_backtest",
    "rules_check",
    "rules_simulate",
    "schedule_check",
    "service_create",
    "team_add_member",
    "team_create",
]
