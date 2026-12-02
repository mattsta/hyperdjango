#!/usr/bin/env python3
# hyper-test: db_isolated
"""The incident machine, every transition, in the database (row B3, §5.1).

Through the event intake (``services.hyperpager.events.record_event``) and the
machine's verbs (``services.hyperpager.incidents``), over the tables ``hyper
setup`` creates:

* grouping: a per-alert service gives each alert its own incident; a window
  service puts the alerts it triggers within its window into one, and a
  resolved incident takes no more;
* urgency: every rule against every severity (the pure table), and the
  incident a severity makes;
* every move the source makes — an alert acknowledged acknowledges its
  triggered incident, the last alert of an incident to resolve resolves it, an
  alert born resolved makes an incident triggered and resolved at once — and
  every move a person makes, each allowed one taken and each refused one
  refused with nothing written;
* a source triggering an alert still open under an incident a person resolved
  moves it to a new incident (``alert.regrouped``);
* concurrency: eight alerts of one incident resolving at once resolve it once;
  a person's acknowledge racing the source's moves it once; eight keys
  triggered at once into one window make one incident of eight;
* every incident's log is whole: transitions numbered 1..seq, each starting
  where the previous ended, an activity event per transition with its actor,
  and ``alert_count`` equal to the alerts that name it.

Peak RSS: 395 MB measured (the service app imported, set up and seeded).
"""

import asyncio
import threading
from datetime import timedelta

from hyperdjango.audit import Actor, ActorVia, EntityRef, activity_for
from hyperdjango.auth.user import User
from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.orgs import Organization, org_context
from hyperdjango.services_registry import app_path, seed_path
from hyperdjango.testkit import (
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)
from hyperdjango.threadstart import platform_thread
from services.hyperpager.app import app
from services.hyperpager.decide import service_defaults_text
from services.hyperpager.events import INGEST_SCOPE, EventPayload, record_event
from services.hyperpager.incidents import (
    MOVES,
    IncidentNotFound,
    IncidentRefused,
    acknowledge,
    resolve,
)
from services.hyperpager.models import (
    Alert,
    EventAction,
    Grouping,
    Incident,
    IncidentState,
    IncidentTransition,
    IntegrationKey,
    PagerService,
    Severity,
    TransitionCause,
    Urgency,
    UrgencyRule,
)
from services.hyperpager.rules.evaluate import evaluate
from services.hyperpager.rules.held import defaults_program
from services.hyperpager.rules.model import Stage

APP = app_path("hyperpager")
SEED = seed_path("hyperpager")
DB_URL = isolated_database_url()

_THREADS = 8
_WINDOW_SECONDS = 600
T, A, R = EventAction.TRIGGER, EventAction.ACKNOWLEDGE, EventAction.RESOLVE
TRIG, ACK, RES = (
    IncidentState.TRIGGERED,
    IncidentState.ACKNOWLEDGED,
    IncidentState.RESOLVED,
)
SOURCE = Actor(None, ActorVia.SERVICE)
TRANSITION_VERBS = frozenset(
    {"incident.triggered", "incident.acknowledged", "incident.resolved"}
)
"""The events a transition records (an incident's trail also holds its
escalation's — ``incident.unrouted`` here, the services having no policy)."""


class Ctx:
    def __init__(self, db: Database, org_id: int, person: Actor) -> None:
        self.db = db
        self.org_id = org_id
        self.person = person
        self.keys: dict[str, int] = {}
        self.serial = 0

    def fresh(self) -> str:
        self.serial += 1
        return f"dedup-{self.serial}"

    async def service(self, name: str, **rules) -> None:
        with org_context(self.org_id):
            service = PagerService(name=name, **rules)
            await service.save(db=self.db)
            minted = await IntegrationKey.mint(
                by=self.person.id,
                scopes=INGEST_SCOPE,
                service_id=service.id,
                db=self.db,
            )
        self.keys[name] = minted.instance.id

    async def send(
        self,
        service: str,
        action: EventAction,
        dedup: str,
        *,
        severity: Severity = Severity.ERROR,
        offset: float = 0.0,
    ) -> None:
        at = utc_now() + timedelta(seconds=offset)
        with org_context(self.org_id):
            await record_event(
                self.keys[service],
                action,
                dedup_key=dedup,
                payload=EventPayload(
                    summary=f"{service} {dedup}",
                    source="probe",
                    severity=severity,
                    timestamp=at,
                )
                if action is T
                else None,
                timestamp=at,
                actor=SOURCE,
                db=self.db,
            )

    async def alert(self, dedup: str) -> Alert:
        with org_context(self.org_id):
            found = (
                await Alert.objects.using(self.db)
                .filter(dedup_key=dedup)
                .order_by("-valid_from")
                .first()
            )
        assert found is not None, dedup
        return found

    async def incident_of(self, dedup: str) -> Incident:
        alert = await self.alert(dedup)
        assert alert.incident_id is not None, dedup
        return await self.incident(alert.incident_id)

    async def incident(self, incident_id: int) -> Incident:
        with org_context(self.org_id):
            found = await Incident.objects.using(self.db).filter(id=incident_id).first()
        assert found is not None, incident_id
        return found

    async def moves(self, incident_id: int) -> list[IncidentTransition]:
        with org_context(self.org_id):
            return (
                await IncidentTransition.objects.using(self.db)
                .filter(incident_id=incident_id)
                .order_by("seq")
                .all()
            )

    async def ack(self, incident_id: int) -> Incident:
        with org_context(self.org_id):
            return await acknowledge(incident_id, by=self.person, db=self.db)

    async def res(self, incident_id: int) -> Incident:
        with org_context(self.org_id):
            return await resolve(incident_id, by=self.person, db=self.db)


def _path(
    moves: list[IncidentTransition],
) -> list[tuple[IncidentState, TransitionCause]]:
    return [(m.to_state, m.cause) for m in moves]


def test_urgency_table() -> None:
    print("\n── Urgency: every rule against every severity ──")
    high = {Severity.CRITICAL, Severity.ERROR}
    at = utc_now()
    wrong = []
    for rule in UrgencyRule:
        # The service's setting is a default rule of the event stage.
        text = service_defaults_text(PagerService(name="table", urgency_rule=rule))
        program = defaults_program(0, text, Stage.EVENT)
        for severity in (*Severity, None):
            facts = {} if severity is None else {"event.severity": severity.value}
            got = evaluate([program], facts, at).value("urgency")
            want = (
                Urgency.HIGH
                if rule is UrgencyRule.HIGH
                or (rule is UrgencyRule.BY_SEVERITY and severity in high)
                else Urgency.LOW
            )
            if got != want.value:
                wrong.append((rule, severity, got))
    check("every (rule, severity) maps to its urgency", wrong == [], repr(wrong))


async def test_source_moves(c: Ctx) -> None:
    print("\n── The source's moves: trigger, acknowledge, resolve ──")
    critical, warning = c.fresh(), c.fresh()
    await c.send("per-alert", T, critical, severity=Severity.CRITICAL)
    await c.send("per-alert", T, warning, severity=Severity.WARNING)
    first, second = await c.incident_of(critical), await c.incident_of(warning)
    check(
        "a per-alert service gives each alert its own incident",
        first.id != second.id and first.alert_count == 1 == second.alert_count,
    )
    check(
        "…urgency follows the severity (critical high, warning low)",
        first.urgency is Urgency.HIGH and second.urgency is Urgency.LOW,
    )
    check(
        "…and the title is the alert's summary",
        first.title == f"per-alert {critical}",
        first.title,
    )
    await c.send("per-alert", A, critical, offset=1)
    acked = await c.incident(first.id)
    await c.send("per-alert", R, critical, offset=2)
    done = await c.incident(first.id)
    check(
        "the source acknowledging its alert acknowledges the incident",
        acked.state is ACK and acked.acknowledged_by is None,
        repr(acked),
    )
    check(
        "…and resolving its only alert resolves it",
        done.state is RES and done.resolved_at is not None and done.seq == 3,
        repr(done),
    )
    check(
        "the log: triggered, acknowledged, resolved — each with its cause",
        _path(await c.moves(first.id))
        == [
            (TRIG, TransitionCause.ALERT_TRIGGERED),
            (ACK, TransitionCause.ALERT_ACKNOWLEDGED),
            (RES, TransitionCause.ALERTS_RESOLVED),
        ],
    )
    with org_context(c.org_id):
        events = await activity_for(EntityRef("incident", first.id))
    check(
        "an activity event per transition, the source as its actor",
        sorted(e.verb for e in events if e.verb in TRANSITION_VERBS)
        == ["incident.acknowledged", "incident.resolved", "incident.triggered"]
        and all(
            e.via is ActorVia.SERVICE and e.actor_id is None
            for e in events
            if e.verb in TRANSITION_VERBS
        ),
        repr([(e.verb, e.via) for e in events]),
    )
    born = c.fresh()
    await c.send("per-alert", R, born, offset=2)
    await c.send("per-alert", T, born, offset=1)
    late = await c.incident_of(born)
    check(
        "an alert born resolved makes an incident triggered and resolved at once",
        late.state is RES
        and _path(await c.moves(late.id))
        == [
            (TRIG, TransitionCause.ALERT_TRIGGERED),
            (RES, TransitionCause.ALERTS_RESOLVED),
        ],
    )


async def test_window(c: Ctx) -> None:
    print("\n── Window grouping ──")
    one, two = c.fresh(), c.fresh()
    await c.send("window", T, one)
    await c.send("window", T, two)
    first = await c.incident_of(one)
    check(
        "two alerts within the window are one incident",
        (await c.incident_of(two)).id == first.id and first.alert_count == 2,
        repr(first),
    )
    await c.send("window", R, one, offset=1)
    check(
        "one of its alerts resolving leaves it open",
        (await c.incident(first.id)).state is TRIG,
    )
    await c.send("window", R, two, offset=1)
    check(
        "the last of its alerts resolving resolves it",
        (await c.incident(first.id)).state is RES,
    )
    three = c.fresh()
    await c.send("window", T, three, offset=2)
    check(
        "a resolved incident takes no more alerts: the next is a new incident",
        (await c.incident_of(three)).id != first.id,
    )
    await c.send("window", R, three, offset=3)


async def _incident_in(c: Ctx, state: IncidentState) -> Incident:
    dedup = c.fresh()
    await c.send("per-alert", T, dedup)
    incident = await c.incident_of(dedup)
    if state is ACK:
        incident = await c.ack(incident.id)
    elif state is RES:
        incident = await c.res(incident.id)
    return incident


async def test_person_moves(c: Ctx) -> None:
    print("\n── A person's moves: every allowed one, every refused one ──")
    verbs = {ACK: c.ack, RES: c.res}
    for start in IncidentState:
        for target, verb in verbs.items():
            incident = await _incident_in(c, start)
            assert incident.state is start
            before = await c.moves(incident.id)
            if target in MOVES[start]:
                moved = await verb(incident.id)
                after = await c.moves(incident.id)
                stamped = moved.acknowledged_by if target is ACK else moved.resolved_by
                check(
                    f"{start.value} → {target.value}: moved, by the person, logged",
                    moved.state is target
                    and moved.seq == incident.seq + 1
                    and stamped == c.person.id
                    and len(after) == len(before) + 1
                    and after[-1].from_state is start
                    and after[-1].actor_id == c.person.id
                    and after[-1].actor_via == ActorVia.SESSION.value,
                    repr(moved),
                )
                continue
            try:
                await verb(incident.id)
            except IncidentRefused:
                refused = True
            else:
                refused = False
            unchanged = await c.incident(incident.id)
            check(
                f"{start.value} → {target.value}: refused, nothing written",
                refused
                and unchanged.state is start
                and unchanged.seq == incident.seq
                and len(await c.moves(incident.id)) == len(before),
            )
    try:
        await c.ack(2**31 - 1)
    except IncidentNotFound:
        missing = True
    else:
        missing = False
    check("a missing incident is IncidentNotFound", missing)


async def test_regroup(c: Ctx) -> None:
    print("\n── A source still firing after a person resolved ──")
    dedup = c.fresh()
    await c.send("per-alert", T, dedup)
    old = await c.incident_of(dedup)
    await c.res(old.id)
    await c.send("per-alert", T, dedup, offset=1)
    alert = await c.alert(dedup)
    new = await c.incident_of(dedup)
    check(
        "the open alert moves to a new triggered incident",
        alert.valid_until is None
        and new.id != old.id
        and new.state is TRIG
        and new.alert_count == 1,
        repr(new),
    )
    check(
        "…the resolved one keeps its state and gives up the alert",
        (await c.incident(old.id)).state is RES
        and (await c.incident(old.id)).alert_count == 0,
    )
    with org_context(c.org_id):
        moved = await activity_for(EntityRef("alert", alert.id))
    check(
        "…recorded on the alert",
        [(e.verb, e.detail) for e in moved]
        == [("alert.regrouped", {"from_incident": old.id, "to_incident": new.id})],
        repr([(e.verb, e.detail) for e in moved]),
    )
    await c.send("per-alert", A, dedup, offset=2)
    check(
        "an acknowledge then reaches the new incident",
        (await c.incident(new.id)).state is ACK,
    )
    await c.send("per-alert", R, dedup, offset=3)


def _at_once(count: int, make) -> list[BaseException]:
    """Run ``make(n)`` (a coroutine) on ``count`` threads released together."""
    start = threading.Barrier(count)
    failures: list[BaseException] = []

    async def one(n: int) -> None:
        start.wait()
        await make(n)

    def runner(n: int):
        def run_one() -> None:
            try:
                asyncio.run(one(n))
            except BaseException as exc:  # noqa: BLE001 — recorded, checked below
                failures.append(exc)

        return run_one

    threads = [
        platform_thread(runner(n), name=f"hyperpager-incident-{n}")
        for n in range(count)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return failures


async def test_concurrency(c: Ctx) -> None:
    print("\n── Concurrency ──")
    keys = [c.fresh() for _ in range(_THREADS)]
    failures = await asyncio.to_thread(
        _at_once, _THREADS, lambda n: c.send("window", T, keys[n])
    )
    ids = {(await c.incident_of(k)).id for k in keys}
    one = await c.incident(next(iter(ids)))
    check("no trigger failed", failures == [], repr(failures))
    check(
        f"{_THREADS} keys triggered at once into a window: one incident of {_THREADS}",
        len(ids) == 1 and one.alert_count == _THREADS,
        repr(ids),
    )
    failures = await asyncio.to_thread(
        _at_once, _THREADS, lambda n: c.send("window", R, keys[n], offset=1)
    )
    resolved = [m for m in await c.moves(one.id) if m.to_state is RES]
    check("no resolve failed", failures == [], repr(failures))
    check(
        f"its {_THREADS} alerts resolving at once resolve it exactly once",
        (await c.incident(one.id)).state is RES and len(resolved) == 1,
        repr(resolved),
    )
    dedup = c.fresh()
    await c.send("per-alert", T, dedup)
    raced = await c.incident_of(dedup)

    async def racer(n: int) -> None:
        if n == 0:
            await c.send("per-alert", A, dedup, offset=1)
        else:
            await c.ack(raced.id)

    failures = await asyncio.to_thread(_at_once, 2, racer)
    acks = [m for m in await c.moves(raced.id) if m.to_state is ACK]
    check(
        "a person's acknowledge racing the source's: moved once",
        len(acks) == 1 and all(isinstance(f, IncidentRefused) for f in failures),
        repr((acks, failures)),
    )


async def test_logs_are_whole(c: Ctx) -> None:
    print("\n── Every incident's log is whole ──")
    with org_context(c.org_id):
        incidents = await Incident.objects.using(c.db).order_by("id").all()
        alerts = await Alert.objects.using(c.db).all()
    named: dict[int, int] = {}
    for alert in alerts:
        if alert.incident_id is not None:
            named[alert.incident_id] = named.get(alert.incident_id, 0) + 1
    broken: list[str] = []
    for incident in incidents:
        moves = await c.moves(incident.id)
        chain = [m.from_state for m in moves] == [None] + [
            m.to_state for m in moves[:-1]
        ]
        if [m.seq for m in moves] != list(range(1, incident.seq + 1)) or not chain:
            broken.append(f"{incident.id}: log {[(m.seq, m.to_state) for m in moves]}")
        if moves and moves[-1].to_state is not incident.state:
            broken.append(f"{incident.id}: ends {moves[-1].to_state}")
        if incident.alert_count != named.get(incident.id, 0):
            broken.append(f"{incident.id}: count {incident.alert_count}")
        with org_context(c.org_id):
            events = await activity_for(EntityRef("incident", incident.id), limit=100)
        events = [e for e in events if e.verb in TRANSITION_VERBS]
        if len(events) != len(moves):
            broken.append(f"{incident.id}: {len(events)} events, {len(moves)} moves")
    check(
        f"{len(incidents)} incidents: seq 1..n, chained, counted, audited",
        broken == [] and len(incidents) > 10,
        "\n".join(broken),
    )


async def run_tests() -> None:
    async with app.lifespan():
        db = app.db
        acme = await Organization.objects.filter(slug="acme").first()
        maya = await User.objects.filter(username="maya").first()
        assert acme is not None and maya is not None
        c = Ctx(db, acme.id, Actor(maya.id, ActorVia.SESSION))
        await c.service("per-alert")
        await c.service(
            "window",
            grouping=Grouping.WINDOW,
            grouping_window_seconds=_WINDOW_SECONDS,
            urgency_rule=UrgencyRule.HIGH,
        )
        test_urgency_table()
        await test_source_moves(c)
        await test_window(c)
        await test_person_moves(c)
        await test_regroup(c)
        await test_concurrency(c)
        await test_logs_are_whole(c)


def main() -> bool:
    hyper_setup(APP, seed=SEED)
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
