"""HyperPager — the on-call lookup's warm path.

``oncall_held_resolve``
    64 lookups on the warm path with the version read taken out (that is one
    primary-key read, the driver's own row): this thread's held definition —
    a weekly New York rotation, a weekday business-hours layer above it and an
    override — is found for the version read (``held_for``) and resolved at
    instants 37 minutes apart across two days (``resolve``), restricted hours,
    the override and the rotation's handoff included

``rules_evaluate``
    64 routing decisions at the event stage over this thread's compiled
    programs for a built-in, an organization and a service rule set (a
    suppression glob, severity lists, 40 indexed per-service rules, a
    business-hours window), each input's facts read into slots once per
    program, candidates narrowed by the discrimination index

``pager_ingest``
    4 event intakes through ``events.record_event`` -- the I10 path, the one
    the HTTP route runs after it has authenticated the key: each a NEW alert
    (its own dedup key), so each folds the alert, opens an incident, starts
    its escalation run, writes level 1's pages and their notifications and
    the run's deadline, publishes on the bus, and commits -- about 29
    statements in one transaction (``scripts/count_hyperpager_intake.py``).
    Needs PostgreSQL: the service's tables and its seed are installed by
    ``hyper setup`` in a schema of their own, ``scale_pager``, of the
    database the runner is given; each thread ingests for one of the seed's
    services through its own integration key. Its I10 budget and the
    measurement it was set from are PagerPlan row H4 / services/hyperpager
    OPERATIONS.md "Scale".

Each thread holds its own definition in its own native thread slot, as a
server's worker thread does; what threads share is what production shares —
the pinned zone clock and its transition tables (and, for the intake, one
``Database`` and its pool, and the organization's rows).
"""

import asyncio
import os
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from hyperdjango._hyperdjango_native import _db_release_thread_conn

from benchmarks.scaling.core import at_thread_end
from benchmarks.scaling.registry import ScalingWorkload, register
from benchmarks.scaling.workloads._fixtures import own_str
from hyperdjango.auth.user import User
from hyperdjango.channels import PgChannelLayer, set_channel_layer
from hyperdjango.database import Database
from hyperdjango.orgs import Organization, org_context
from hyperdjango.services_registry import app_path, seed_path
from hyperdjango.testkit import hyper_setup
from services.hyperpager.lookup import Held, held_for, hold
from services.hyperpager.oncall import (
    Cover,
    CoverKind,
    Rotation,
    ScheduleDefinition,
    resolve,
)
from services.hyperpager.rules.catalog import Scope
from services.hyperpager.rules.evaluate import compile_stage, evaluate
from services.hyperpager.rules.model import Stage
from services.hyperpager.rules.parse import parse

# The service reads its database when it is imported: imported on first use,
# after the intake workload's setup has pointed it at the scale schema.
lazy from services.hyperpager.app import app as pager_app
lazy from services.hyperpager.events import INGEST_SCOPE, EventPayload, record_event
lazy from services.hyperpager.models import (
    EventAction,
    IntegrationKey,
    PagerService,
    Severity,
)

_BATCH = 64
_COVERS = ("services/hyperpager/lookup.py", "services/hyperpager/oncall.py")
_ZONE = "America/New_York"
_DAY = datetime(2026, 11, 2, tzinfo=UTC)
_TENANT = 1
_VERSION = 7


def _definition(index: int) -> ScheduleDefinition:
    """The seed's shape, this thread's own objects."""
    start = date(2026, 10, 26)
    since = _DAY - timedelta(days=30)
    weekly = Rotation(
        position=0,
        zone=own_str(_ZONE),
        start_date=start,
        handoffs=(540,),
        members=(index + 11, index + 12, index + 13),
        valid_from=since,
        boundaries_per_turn=7,
    )
    hours = Rotation(
        position=1,
        zone=own_str(_ZONE),
        start_date=start,
        handoffs=(540,),
        members=(index + 11,),
        valid_from=since,
        restrictions=tuple((d * 1440 + 540, d * 1440 + 1020) for d in range(5)),
    )
    override = Cover(
        index + 13,
        _DAY + timedelta(hours=20),
        _DAY + timedelta(hours=24),
        CoverKind.OVERRIDE,
        -1,
    )
    return ScheduleDefinition(rotations=(weekly, hours), overrides=(override,))


def make_oncall_held_resolve(index: int) -> Callable[[int], None]:
    key = (own_str("bench-pager"), index + 1)
    # This thread's own horizon, as a server thread's miss computes it: a
    # module-level instant here would be one object every thread reads.
    lo = _DAY + timedelta(minutes=index % 7)
    hold(key, Held(_TENANT, _VERSION, lo, lo + timedelta(days=2), _definition(index)))
    instants = [lo + timedelta(minutes=37 * n) for n in range(_BATCH)]

    def work(_i: int) -> None:
        for at in instants:
            held = held_for(key, _TENANT, _VERSION, at)
            assert held is not None
            resolve(held.definition, at)

    return work


@register
def _oncall_held_resolve() -> ScalingWorkload:
    return ScalingWorkload(
        name="oncall_held_resolve",
        area="pager",
        make_work=make_oncall_held_resolve,
        description=(
            "on-call lookup, warm, version read taken out: this thread's held "
            "definition (weekly New York rotation, business-hours layer, an "
            "override) found and resolved at 64 instants over two days"
        ),
        covers=_COVERS,
        ops_per_call=_BATCH,
    )


_RULES_COVERS = ("services/hyperpager/rules/evaluate.py",)

_BUILTIN_RULES = """
on event:
  when event.severity in [critical, error] then set urgency high
  when always then set urgency low
"""

_ORG_RULES = """
on event:
  staging: when event.source matches "staging-*" then suppress stop
  when event.severity == critical and event.details.region == "eu" then set priority 1
  when during mon-fri 09:00-17:00 in "America/New_York" then label hours = "business"
"""

_SERVICE_RULES = "on event:\n" + "".join(
    f'  when service.name == "svc-{n}" then label owner = "team-{n % 7}"\n'
    for n in range(40)
)


def make_rules_evaluate(index: int) -> Callable[[int], None]:
    # The thread's own programs, as the rule store holds them per thread.
    chain = [
        compile_stage(scope, 1, parse(text), Stage.EVENT)
        for scope, text in (
            (Scope.BUILTIN, _BUILTIN_RULES),
            (Scope.ORGANIZATION, _ORG_RULES),
            (Scope.SERVICE, _SERVICE_RULES),
        )
    ]
    severities = ("critical", "error", "warning", "info")
    inputs = [
        {
            own_str("event.severity"): own_str(severities[n % 4]),
            own_str("event.source"): own_str("staging-1" if n % 9 == 0 else f"web-{n}"),
            own_str("event.details.region"): own_str("eu" if n % 2 else "us"),
            own_str("service.name"): own_str(f"svc-{(n + index) % 50}"),
        }
        for n in range(_BATCH)
    ]
    instants = [_DAY + timedelta(minutes=97 * n) for n in range(_BATCH)]

    def work(_i: int) -> None:
        for facts, at in zip(inputs, instants, strict=True):
            evaluate(chain, facts, at)

    return work


@register
def _rules_evaluate() -> ScalingWorkload:
    return ScalingWorkload(
        name="rules_evaluate",
        area="pager",
        make_work=make_rules_evaluate,
        description=(
            "routing rules, event stage: 64 decisions over this thread's "
            "compiled built-in, organization and service programs (glob, "
            "lists, a window, 40 indexed per-service rules)"
        ),
        covers=_RULES_COVERS,
        ops_per_call=_BATCH,
    )


# ── the intake ───────────────────────────────────────────────────────────────

#: Intakes per call: each is a transaction of ~29 round trips, so four keep a
#: call well above the loop's own run_until_complete.
_INGEST_BATCH = 4
_INGEST_SCHEMA = "scale_pager"
_INGEST_COVERS = (
    "services/hyperpager/events.py",
    "services/hyperpager/incidents.py",
    "services/hyperpager/escalation_runs.py",
    "services/hyperpager/paging.py",
)


@dataclass(slots=True)
class _IngestFixture:
    """What setup established: the organization, and one integration key per
    seeded service (thread ``i`` ingests through ``keys[i % len(keys)]``)."""

    org_id: int = 0
    keys: list[int] = field(default_factory=list)


_INGEST = _IngestFixture()


def _scale_url() -> str:
    # env-boundary: a benchmark points at whatever database the operator
    # gives it; there is no suite locator here.
    base = os.environ.get("DATABASE_URL", "postgres://localhost/hyperdjango_bench")
    joiner = "&" if "?" in base else "?"
    return f"{base}{joiner}options=-csearch_path%3D{_INGEST_SCHEMA}%2Cpublic"


def _ingest_setup() -> None:
    """The service's schema and seed in ``scale_pager`` (``hyper setup``, drop
    and seed: every run starts from the seed), the service's pool connected,
    and an integration key minted per seeded service."""
    if _INGEST.keys:
        return
    base = os.environ.get("DATABASE_URL", "postgres://localhost/hyperdjango_bench")

    async def schema() -> None:
        plain = Database(base, max_size=2)
        await plain.connect()
        try:
            await plain.execute(f"CREATE SCHEMA IF NOT EXISTS {_INGEST_SCHEMA}")
        finally:
            await plain.disconnect()

    asyncio.run(schema())
    url = _scale_url()
    # env-boundary: the service module reads its locator when it is first
    # imported (below), and the setup subprocess inherits it.
    os.environ["HYPER_DATABASE_URL"] = url
    os.environ["HYPERPAGER_INGEST_CEILING_PER_MINUTE"] = "100000000"
    # One secret for setup, seed and this process (a run's own) -- the keys
    # are signed.
    os.environ.setdefault("HYPER_SECRET_KEY", secrets.token_urlsafe(48))
    hyper_setup(
        app_path("hyperpager"),
        seed=seed_path("hyperpager"),
        drop=True,
        env={**os.environ, "HYPER_DATABASE_URL": url},
    )

    async def keys() -> None:
        db = pager_app.db
        await db.connect()
        # The live dashboard's hints travel on the channel layer, as the
        # service's startup installs it: LISTEN/NOTIFY on the same database.
        layer = PgChannelLayer(database_url=url)
        await layer.connect()
        set_channel_layer(layer)
        acme = await Organization.objects.using(db).filter(slug="acme").first()
        maya = await User.objects.using(db).filter(username="maya").first()
        assert acme is not None and maya is not None, "the seed's acme / maya"
        _INGEST.org_id = acme.id
        with org_context(acme.id):
            for service in await PagerService.objects.using(db).order_by("id").all():
                minted = await IntegrationKey.mint(
                    by=maya.id, scopes=INGEST_SCOPE, service_id=service.id, db=db
                )
                _INGEST.keys.append(minted.instance.id)
        # This (main) thread's own connection back to the pool: the measured
        # threads pin theirs.
        _db_release_thread_conn(db.pool_handle)

    asyncio.run(keys())


def make_pager_ingest(index: int) -> Callable[[int], None]:
    db = pager_app.db
    handle = db.pool_handle

    def release() -> None:
        _db_release_thread_conn(handle)

    at_thread_end(release)  # registered first, so run last: after the loop closes
    loop = asyncio.new_event_loop()
    at_thread_end(loop.close)
    key = _INGEST.keys[index % len(_INGEST.keys)]
    org_id = _INGEST.org_id
    prefix = own_str(f"scale-{index}-{secrets.token_hex(4)}-")
    payload = EventPayload(
        summary=own_str("p99 over budget"),
        source=own_str("scaling"),
        severity=Severity.ERROR,
    )
    sequence = [0]

    async def batch() -> None:
        for _ in range(_INGEST_BATCH):
            sequence[0] += 1
            await record_event(
                key,
                EventAction.TRIGGER,
                dedup_key=f"{prefix}{sequence[0]}",
                payload=payload,
                db=db,
            )

    def work(_i: int) -> None:
        # The organization the intake acts in, as the HTTP route's key
        # resolution establishes it; the batch's task copies this context.
        with org_context(org_id):
            loop.run_until_complete(batch())

    return work


@register
def _pager_ingest() -> ScalingWorkload:
    return ScalingWorkload(
        name="pager_ingest",
        area="pager",
        make_work=make_pager_ingest,
        description=(
            "4 intakes through record_event, each a new alert: fold, incident, "
            "escalation run, level-1 pages, notifications, deadline, bus -- "
            "one ~29-statement transaction each, on this thread's own service key"
        ),
        covers=_INGEST_COVERS,
        ops_per_call=_INGEST_BATCH,
        needs_database=True,
        setup=_ingest_setup,
    )
