#!/usr/bin/env python3
# hyper-test: db_isolated
"""Escalation runs, step by step, by the caller's clock (row B6, I5, I7).

Through the intake (``record_event(at=)``), the incident verbs and the
deadline ledger fired in this process at named instants
(``hyperdjango.deadlines.run_due(at=)``, plan D21), over a policy of two
levels (tom, then ines; five minutes each), one repeat, and maya as
fallback:

* I5: an incident nobody acknowledges pages tom, ines, tom, ines, then maya,
  each a level's timeout after the last, and the run ends EXHAUSTED with no
  deadline left — never silently stuck; nothing pages before its timeout;
* I7: acknowledged after the second page, the run stops, its timeout is
  cancelled, and however far the clock goes nothing more is paged; resolved
  by the source, the same;
* an incident born resolved pages nobody, and one whose service has no
  policy is recorded unrouted;
* a reachability read lays out at most ``REACH_SCHEDULE_DAYS_MAX``
  schedule-days: five schedules over a year are refused naming the longest
  horizon they may ask for, and the largest policy the writer accepts is
  always read over the write-time horizon;
* the property: for random sequences of waits, acknowledgements and
  resolves, the pages are exactly a model's — the levels and rounds in
  order, each only once its timeout passed, none after the incident left
  triggered — and at every point a running run has exactly one pending
  deadline and a stopped one none.

The instants lie a day ahead of the real clock, so the application's own
sweeper (started with it, firing by real time) never fires them.

Peak RSS: 410 MB measured (the service app imported, set up and seeded).
"""

import asyncio
from datetime import timedelta

from hypothesis import given, settings
from hypothesis import strategies as st

from hyperdjango.audit import Actor, ActorVia, EntityRef, activity_for
from hyperdjango.auth.user import User
from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.deadlines import Deadline, DeadlineState, run_due
from hyperdjango.orgs import Organization, org_context
from hyperdjango.services_registry import app_path, seed_path
from hyperdjango.testkit import (
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
    run_property,
)
from services.hyperpager import escalation
from services.hyperpager.app import app, orgs
from services.hyperpager.escalation_runs import RUN_SUBJECT, STEP_KIND
from services.hyperpager.events import INGEST_SCOPE, EventPayload, record_event
from services.hyperpager.incidents import acknowledge
from services.hyperpager.models import (
    Alert,
    EscalationRun,
    EventAction,
    Incident,
    IntegrationKey,
    Page,
    PagerService,
    RunState,
    Severity,
    TargetKind,
)
from services.hyperpager.models.escalation import MAX_LEVELS, MAX_TARGETS_PER_LEVEL
from services.hyperpager.models.schedules import COVERAGE_DAYS_MAX
from services.hyperpager.reachability import LevelView, Target

APP = app_path("hyperpager")
SEED = seed_path("hyperpager")
DB_URL = isolated_database_url()

_EXAMPLES = 25
_MAX_ACTIONS = 8
TIMEOUT = timedelta(minutes=5)
T, A, R = EventAction.TRIGGER, EventAction.ACKNOWLEDGE, EventAction.RESOLVE
WALK = [(1, 0), (2, 0), (1, 1), (2, 1), (0, 1)]
"""(level, round) of every step of the policy, fallback last."""


class Ctx:
    def __init__(self, db: Database, org_id: int, users: dict[str, int]) -> None:
        self.db = db
        self.org_id = org_id
        self.users = users
        self.keys: dict[str, int] = {}
        self.serial = 0

    def fresh(self) -> str:
        self.serial += 1
        return f"esc-{self.serial}"

    async def service(self, name: str, *, policy_id: int | None) -> None:
        with org_context(self.org_id):
            service = PagerService(name=name)
            await service.save(db=self.db)
            if policy_id is not None:
                await escalation.assign_policy(
                    service.id, policy_id, by=self.person("maya"), db=self.db
                )
            minted = await IntegrationKey.mint(
                by=self.users["maya"],
                scopes=INGEST_SCOPE,
                service_id=service.id,
                db=self.db,
            )
        self.keys[name] = minted.instance.id

    def person(self, name: str) -> Actor:
        return Actor(self.users[name], ActorVia.SESSION)

    async def send(self, service: str, action: EventAction, dedup: str, at) -> None:
        with org_context(self.org_id):
            await record_event(
                self.keys[service],
                action,
                dedup_key=dedup,
                payload=EventPayload(
                    summary=dedup, source="probe", severity=Severity.ERROR, timestamp=at
                )
                if action is T
                else None,
                timestamp=at,
                at=at,
                db=self.db,
            )

    async def incident(self, dedup: str) -> Incident:
        with org_context(self.org_id):
            alert = (
                await Alert.objects.using(self.db)
                .filter(dedup_key=dedup)
                .order_by("-id")
                .first()
            )
            assert alert is not None and alert.incident_id is not None, dedup
            found = (
                await Incident.objects.using(self.db)
                .filter(id=alert.incident_id)
                .first()
            )
        assert found is not None
        return found

    async def run_of(self, incident_id: int) -> EscalationRun | None:
        with org_context(self.org_id):
            return (
                await EscalationRun.objects.using(self.db)
                .filter(incident_id=incident_id)
                .first()
            )

    async def pages(self, incident_id: int) -> list[tuple[int, str, int, int]]:
        """(step, who, level, round), in step order."""
        names = {v: k for k, v in self.users.items()}
        with org_context(self.org_id):
            rows = (
                await Page.objects.using(self.db)
                .filter(incident_id=incident_id)
                .order_by("step", "user_id")
                .all()
            )
        return [(p.step, names[p.user_id], p.level, p.round) for p in rows]

    async def pending(self, run_id: int) -> int:
        return await Deadline.objects.filter(
            kind=STEP_KIND,
            subject_type=RUN_SUBJECT,
            subject_id=run_id,
            state=DeadlineState.QUEUED,
        ).count()

    async def ack(self, incident_id: int, at) -> None:
        with org_context(self.org_id):
            await acknowledge(incident_id, by=self.person("maya"), at=at, db=self.db)

    async def sweep(self, at) -> None:
        await run_due(at=at, db=self.db)


def _expected(steps: int) -> list[tuple[int, str, int, int]]:
    who = {(1, 0): "tom", (2, 0): "ines", (1, 1): "tom", (2, 1): "ines", (0, 1): "maya"}
    return [(n + 1, who[WALK[n]], *WALK[n]) for n in range(steps)]


async def test_walk(c: Ctx, t0) -> None:
    print(
        "\n── Nobody acknowledges: every level, every round, then the fallback (I5) ──"
    )
    dedup = c.fresh()
    await c.send("escalating", T, dedup, t0)
    incident = await c.incident(dedup)
    run = await c.run_of(incident.id)
    check(
        "the trigger pages level 1 at once and schedules its timeout",
        run is not None
        and run.state is RunState.RUNNING
        and await c.pages(incident.id) == _expected(1)
        and await c.pending(run.id) == 1,
        repr(run),
    )
    assert run is not None
    await c.sweep(t0 + TIMEOUT - timedelta(seconds=1))
    check(
        "nothing pages before the timeout", await c.pages(incident.id) == _expected(1)
    )
    for n in range(1, len(WALK)):
        await c.sweep(t0 + TIMEOUT * n)
    final = await c.run_of(incident.id)
    check(
        "tom, ines, tom, ines, then maya — a timeout apart",
        await c.pages(incident.id) == _expected(len(WALK)),
        repr(await c.pages(incident.id)),
    )
    check(
        "…and the run is EXHAUSTED with no deadline left",
        final is not None
        and final.state is RunState.EXHAUSTED
        and await c.pending(run.id) == 0,
        repr(final),
    )
    await c.sweep(t0 + timedelta(days=2))
    check("nothing pages after", await c.pages(incident.id) == _expected(len(WALK)))


async def test_ack_stops(c: Ctx, t0) -> None:
    print("\n── Acknowledged: nothing more is paged (I7) ──")
    dedup = c.fresh()
    await c.send("escalating", T, dedup, t0)
    incident = await c.incident(dedup)
    await c.sweep(t0 + TIMEOUT)
    await c.ack(incident.id, t0 + TIMEOUT + timedelta(minutes=1))
    run = await c.run_of(incident.id)
    assert run is not None
    check(
        "the acknowledgement stops the run and cancels its timeout",
        run.state is RunState.ACKNOWLEDGED and await c.pending(run.id) == 0,
        repr(run),
    )
    await c.sweep(t0 + timedelta(days=2))
    check(
        "however far the clock goes, the pages stay tom and ines",
        await c.pages(incident.id) == _expected(2),
        repr(await c.pages(incident.id)),
    )
    resolved = c.fresh()
    await c.send("escalating", T, resolved, t0)
    await c.send("escalating", R, resolved, t0 + timedelta(minutes=2))
    gone = await c.incident(resolved)
    await c.sweep(t0 + timedelta(days=2))
    stopped = await c.run_of(gone.id)
    check(
        "resolved by the source before its timeout: one page, run RESOLVED",
        await c.pages(gone.id) == _expected(1)
        and stopped is not None
        and stopped.state is RunState.RESOLVED,
        repr(stopped),
    )


async def test_no_run(c: Ctx, t0) -> None:
    print("\n── Incidents that page nobody ──")
    born = c.fresh()
    await c.send("escalating", R, born, t0 + timedelta(seconds=2))
    await c.send("escalating", T, born, t0 + timedelta(seconds=1))
    incident = await c.incident(born)
    check(
        "an incident born resolved has no run and no pages",
        await c.run_of(incident.id) is None and await c.pages(incident.id) == [],
    )
    lost = c.fresh()
    await c.send("unrouted", T, lost, t0)
    stray = await c.incident(lost)
    with org_context(c.org_id):
        events = await activity_for(EntityRef("incident", stray.id))
    check(
        "a service with no policy: no run, recorded as incident.unrouted",
        await c.run_of(stray.id) is None
        and "incident.unrouted" in [e.verb for e in events],
    )


def _model(actions: list[tuple[str, int]]) -> tuple[int, bool]:
    """How many steps a run pages for ``actions`` and whether it stopped."""
    steps, clock, due, stopped = 1, 0, 5, False
    for action, minutes in actions:
        if stopped:
            break
        if action == "wait":
            clock += minutes
            if clock >= due and steps < len(WALK):
                steps += 1
                due = clock + 5
        else:
            clock += 1
            stopped = True
    return steps, stopped


def prop_model(c: Ctx, t0, loop: asyncio.AbstractEventLoop):
    @settings(max_examples=_EXAMPLES, deadline=None)
    @given(
        actions=st.lists(
            st.one_of(
                st.tuples(st.just("wait"), st.integers(1, 12)),
                st.tuples(st.sampled_from(("ack", "resolve")), st.just(0)),
            ),
            max_size=_MAX_ACTIONS,
        )
    )
    def prop(actions) -> None:
        async def run():
            dedup = c.fresh()
            await c.send("escalating", T, dedup, t0)
            incident = await c.incident(dedup)
            run0 = await c.run_of(incident.id)
            assert run0 is not None
            clock = timedelta(0)
            stopped = False
            for action, minutes in actions:
                if stopped:
                    break
                if action == "wait":
                    clock += timedelta(minutes=minutes)
                    await c.sweep(t0 + clock)
                elif action == "ack":
                    clock += timedelta(minutes=1)
                    await c.ack(incident.id, t0 + clock)
                    stopped = True
                else:
                    clock += timedelta(minutes=1)
                    await c.send("escalating", R, dedup, t0 + clock)
                    stopped = True
                state = (await c.run_of(incident.id)).state
                pending = await c.pending(run0.id)
                assert (state is RunState.RUNNING) == (pending == 1), (state, pending)
                assert state is RunState.RUNNING or pending == 0, (state, pending)
            # Then leave it alone: a timeout counts from its step's page, so
            # every remaining step needs a sweep of its own.
            for _ in WALK:
                clock += timedelta(days=1)
                await c.sweep(t0 + clock)
            return await c.pages(incident.id), (await c.run_of(incident.id)).state

        pages, state = loop.run_until_complete(run())
        steps, stopped = _model(actions)
        if stopped:
            assert pages == _expected(steps), (actions, pages)
            # A run that paged its fallback ended EXHAUSTED; an acknowledgement
            # or resolve after that ends the incident, not the run.
            expected = (
                {RunState.EXHAUSTED}
                if steps == len(WALK)
                else {RunState.ACKNOWLEDGED, RunState.RESOLVED}
            )
            assert state in expected, (actions, state)
        else:
            assert pages == _expected(len(WALK)), (actions, pages)
            assert state is RunState.EXHAUSTED, state

    return prop


async def run_tests() -> None:
    async with app.lifespan():
        db = app.db
        acme = await Organization.objects.filter(slug="acme").first()
        assert acme is not None
        users = {}
        for name in ("maya", "tom", "ines"):
            user = await User.objects.filter(username=name).first()
            assert user is not None
            users[name] = user.id
        c = Ctx(db, acme.id, users)
        with org_context(acme.id):
            policy = await escalation.create_policy(
                escalation.PolicySpec(
                    name="Two levels, one repeat",
                    repeat_count=1,
                    levels=(
                        escalation.LevelSpec(
                            5, (Target(TargetKind.USER, users["tom"]),)
                        ),
                        escalation.LevelSpec(
                            5, (Target(TargetKind.USER, users["ines"]),)
                        ),
                    ),
                    fallback=(Target(TargetKind.USER, users["maya"]),),
                ),
                orgs=orgs,
                by=c.person("maya"),
                db=db,
            )
        await c.service("escalating", policy_id=policy.id)
        await c.service("unrouted", policy_id=None)
        t0 = utc_now() + timedelta(days=1)
        await test_walk(c, t0)
        await test_ack_stops(c, t0)
        await test_no_run(c, t0)
        await test_reach_budget(c)
        await asyncio.to_thread(_property_on_its_own_loop, c, t0)


async def test_reach_budget(c: Ctx) -> None:
    print("\n── A reachability read lays out a bounded number of schedule-days ──")
    start = utc_now()
    budget = escalation.REACH_SCHEDULE_DAYS_MAX
    five = (LevelView(1, tuple(Target(TargetKind.SCHEDULE, i) for i in range(1, 6))),)
    allowed = budget // 5
    refusal = ""
    with org_context(c.org_id):
        try:
            await escalation.world_for(
                five,
                start,
                start + timedelta(days=COVERAGE_DAYS_MAX),
                orgs=orgs,
                db=c.db,
            )
        except escalation.PolicyRefused as exc:
            refusal = str(exc)
        held = await escalation.world_for(
            five, start, start + timedelta(days=allowed), orgs=orgs, db=c.db
        )
        largest = tuple(
            LevelView(
                level,
                tuple(
                    Target(TargetKind.SCHEDULE, level * MAX_TARGETS_PER_LEVEL + i)
                    for i in range(MAX_TARGETS_PER_LEVEL)
                ),
            )
            for level in range(MAX_LEVELS + 1)
        )
        written = await escalation.world_for(
            largest,
            start,
            start + timedelta(days=escalation.REACH_DAYS),
            orgs=orgs,
            db=c.db,
        )
    check(
        f"five schedules over {COVERAGE_DAYS_MAX} days are refused before any "
        f"is loaded, naming the {allowed} days this policy may ask for; "
        f"{allowed} days are read",
        f"at most {allowed} days" in refusal and len(held.on_call) == 5,
        refusal,
    )
    check(
        "the largest policy the writer accepts — every level and the fallback "
        "naming distinct schedules — is always read over the write-time horizon",
        len(written.on_call) == (MAX_LEVELS + 1) * MAX_TARGETS_PER_LEVEL,
        str(len(written.on_call)),
    )


def _property_on_its_own_loop(c: Ctx, t0) -> None:
    loop = asyncio.new_event_loop()
    try:
        run_property(prop_model(c, t0, loop))
    finally:
        loop.close()


def main() -> bool:
    hyper_setup(APP, seed=SEED)
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
