"""A named job queue an application or a platform subsystem owns.

The one object the platform's queue consumers hold (messaging's sends,
the change feed's drain, and every service that staffs a queue of its own):

    queue = JobQueue(app.db, name="hyperticket.messages")
    install_messaging(queue)
    queue.install(app)          # workers in this process, readiness checks

* ``await queue.enqueue(SendEmail, recipient_id=7)`` writes the job row in
  the caller's transaction when one is open (so it commits with the change
  that caused it, and is gone on ROLLBACK), the tenant and trace carried;
* ``queue.schedule(Job, every_seconds=3600)`` / ``cron=`` declares a recurring job
  (every_seconds= any positive seconds, cron= five fields or six with seconds), fired
  once per tick across every process (``hyperdjango.jobs.declared``);
* ``queue.dag(nightly)`` declares a DAG (``@dag``) on the queue, written to
  ``jorb_dag_definition`` when it starts; ``queue.schedule(nightly, cron=)``
  fires one run per tick, ``await queue.trigger(nightly, params=)`` starts one
  now and ``await queue.backfill(nightly, start=, end=)`` runs a range of its
  schedule's ticks (``hyperdjango.jobs.dags``, ``hyperdjango.jobs.backfills``);
* ``queue.asset(orders_daily)`` declares an asset (``@asset`` / ``external_asset``)
  -- with its checks -- on the queue, written to ``jorb_asset`` when it starts;
  ``await queue.materialize(orders_daily, partition=)`` starts a materialization
  run and ``await queue.backfill_assets(...)`` a backfill over its partitions
  (``hyperdjango.jobs.assets``, ``hyperdjango.jobs.asset_runs``);
* ``queue.provide(Warehouse, factory_or_instance)`` hands a task parameter
  annotated ``Warehouse`` its client when the job is claimed -- never an
  argument, never stored; factories are built when the queue starts and
  closed when it stops, and the application's ``app.provide`` types are
  injected too (``hyperdjango.jobs.resources``);
* ``queue.on_idle(name, fn, every_seconds=)`` is per-process work on its idle
  workers;
* ``queue.db`` is the database its rows live on;
* ``start`` / ``stop`` / ``is_running`` and ``install(app)`` are the workers
  (:class:`~hyperdjango.jobs.embed.EmbeddedWorkers`, whose housekeeping
  thread also runs the scheduler and the monitor). ``install`` reports the
  queue's readiness by the platform's rule: under the queue's own name, and
  its two halves as ``<queue>.workers`` and ``<queue>.housekeeping``
  (:attr:`JobQueue.readiness`). See ``docs/jobs.md``.

A job is a :class:`~hyperdjango.jobs.pj.Job` subclass the process defines; it
resolves from the job registry, so a queue needs no job packages.
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import ClassVar

from hyperdjango.audit import SYSTEM_ACTOR
from hyperdjango.database import Database
from hyperdjango.process_scope import AuthorityRole, install_authority
from hyperdjango.tenancy import TenantRef
from hyperdjango.tenantref import InheritTenant
from hyperdjango.types import JSONValue
lazy from hyperdjango.app import HyperApp

from .admin_api import AdminAPI, QueueControlOutcome
from .asset_runs import materialize_assets
from .asset_store import AssetSyncReport, sync_assets
from .assets import DeclaredAsset, asset_registry
from .backfills import create_asset_backfill, create_backfill
from .client import JobClient
from .config import WorkerSettings
from .dags import DagRunCreated, DeclaredDag
from .db import (
    DEFAULT_POLL_INTERVAL_SECONDS,
    BoundDatabase,
    jobs_database_for,
)
from .declared import (
    SyncReport,
    sync_dag_definitions,
    sync_declared,
)
from .embed import (
    EmbeddedWorkers,
    QueueReadiness,
    configured_monitor_interval,
    configured_monitor_policy,
    configured_scheduler_interval,
    configured_worker_count,
    readiness_names,
)
from .enqueue_rules import DEFAULT_PRIORITY, TagValue
from .metrics import register_jobs_collectors
from .monitor import MonitorPolicy
from .pj import Job
from .registry import job as job_of
from .registry import registry as job_registry
from .resources import (
    DeclaredResources,
    JobResources,
    ResourceProvider,
    ResourcesNotStarted,
    declared_resources,
    refuse_resource_arguments,
)
from .schedule_spec import DEFAULT_TIMEZONE, ScheduleSpec

# The job classes' endpoints are mounted only on an application
# (install): a queue used to enqueue alone does not import the web layer.
lazy from .job_web import install_job_web


def job_name_of(job_class: type[Job]) -> str:
    """The name a row carries for ``job_class``: the name it declared
    (``@job(name=...)``), else the dotted path it registered under."""
    return job_registry.name_of(job_class)


#: What a schedule fires: a Job subclass, or a module-level async function
#: (wrapped by ``@job`` into one, registered under the function's own path),
#: or a declared DAG (a run per tick).
type Scheduled = type[Job] | Callable[..., Awaitable[JSONValue]] | DeclaredDag


def scheduled_class(
    target: type[Job] | Callable[..., Awaitable[JSONValue]],
) -> type[Job]:
    """The Job class ``target`` fires as."""
    if isinstance(target, type) and issubclass(target, Job):
        return target
    if not inspect.iscoroutinefunction(target):
        raise TypeError(
            f"a schedule fires a Job subclass or a module-level async function, "
            f"got {target!r}"
        )
    return job_of(target)


def _task_signature(
    target: type[Job] | Callable[..., Awaitable[JSONValue]], job_class: type[Job]
) -> inspect.Signature:
    """The parameters a fired job's task is called with: the function's own,
    or the Job subclass's ``task`` without ``self``."""
    if not isinstance(target, type):
        return inspect.signature(target)
    signature = inspect.signature(job_class.task)
    return signature.replace(parameters=list(signature.parameters.values())[1:])


def named_arguments(
    target: type[Job] | Callable[..., Awaitable[JSONValue]],
    job_class: type[Job],
    args: Sequence[JSONValue],
    kwargs: Mapping[str, JSONValue],
) -> dict[str, JSONValue]:
    """``args`` and ``kwargs`` as the one mapping a job row carries: each
    positional value bound to the parameter at its position. A schedule's
    arguments are stored by NAME (the job is called ``task(**kwargs)``), so a
    value that would land in ``*args`` or a positional-only parameter has no
    name to be stored under and is refused here, by name -- as are too many
    values, or one given twice. The one binding: ``JobQueue.schedule(args=)``
    and ``hyper jobs schedules add --args`` (over the class a worker resolves)."""
    if not args:
        return dict(kwargs)
    signature = _task_signature(target, job_class)
    try:
        bound = signature.bind_partial(*args, **kwargs)
    except TypeError as exc:
        raise TypeError(
            f"schedule args= {tuple(args)!r} do not fit {job_name_of(job_class)}'s "
            f"parameters {signature}: {exc}"
        ) from exc
    named: dict[str, JSONValue] = {}
    for parameter_name, value in bound.arguments.items():
        kind = signature.parameters[parameter_name].kind
        if kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.POSITIONAL_ONLY,
        ):
            raise TypeError(
                f"schedule args= reaches {job_name_of(job_class)}'s parameter "
                f"{parameter_name!r}, which takes no name: a scheduled job's "
                "arguments are stored by name, so pass the values to named "
                "parameters (args= positions, or kwargs=)"
            )
        if kind is inspect.Parameter.VAR_KEYWORD:
            named.update(value)
        else:
            named[parameter_name] = value
    return named


# eq=False: a queue is itself (the shutdown path tracks its workers by
# identity), never equal to another with the same name.
@dataclass(slots=True, eq=False)
class JobQueue:
    """A job queue: enqueue in the caller's transaction, workers here."""

    #: Its jobs, schedules and ticks are rows in PostgreSQL that every
    #: process shares (``hyperdjango.process_scope``).
    is_process_shared: ClassVar[bool] = True
    #: The database its rows live on. Handed the application's own database
    #: while the ``JOB_ENGINE_DATABASE_URL`` setting names another, the queue moves
    #: to that one (one shared handle per process); a handle on any other
    #: database is kept as given.
    db: Database
    #: The queue's name: what its rows carry, what ``hyper jobs worker
    #: --queue`` staffs, and its readiness names on ``/ready``.
    name: str
    #: Workers this process runs on the queue. Default: the deployment's
    #: ``[worker] workers``, the count ``hyper jobs worker`` starts.
    workers: int = field(default_factory=configured_worker_count)
    #: Seconds between polls when idle (NOTIFY wakes workers sooner).
    poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS
    #: Seconds between scheduler passes on the workers' housekeeping thread
    #: (``hyperdjango.jobs.housekeeping``); None: a scheduler process fires
    #: the schedules. Default: the deployment's ``[scheduler]
    #: scheduler_interval_seconds``, as ``hyper jobs scheduler`` reads it.
    scheduler_interval_seconds: float | None = field(
        default_factory=configured_scheduler_interval
    )
    #: What the monitor's sweeps on the workers' housekeeping thread do --
    #: retention days, checkpoint retention, the claimed grace, the liveness
    #: grace (:class:`~hyperdjango.jobs.monitor.MonitorPolicy`). Default: the
    #: deployment's (``configured_monitor_policy``: its ``[monitor]`` table
    #: and liveness grace, from jobs.toml and the JOBS_* environment, as
    #: ``hyper jobs monitor`` reads them). None: a ``hyper jobs monitor``
    #: process sweeps.
    monitor: MonitorPolicy | None = field(default_factory=configured_monitor_policy)
    #: Seconds between the monitor's sweeps on that thread. Default: the
    #: deployment's ``[monitor] monitor_interval_seconds``, as ``hyper jobs
    #: monitor`` reads it.
    monitor_interval_seconds: float = field(default_factory=configured_monitor_interval)
    #: The most jobs claimed or running on the queue at once
    #: (jorb_queue.max_active_jobs: Airflow's pool size, Dagster's
    #: concurrency limit), written to its control row when the queue starts
    #: (:meth:`sync_controls`) so every process's claim reads the same one.
    #: None leaves the row's value alone (an operator's `hyper jobs queues
    #: limits`), it does not clear it.
    max_active_jobs: int | None = None
    #: The most jobs the queue starts per ``rate_period_seconds``
    #: (jorb_queue.rate_limit), written the same way. None leaves it alone.
    rate_limit: int | None = None
    #: The window ``rate_limit`` counts in, in seconds
    #: (jorb_queue.rate_period_seconds; 60 on a fresh row). None leaves it
    #: alone.
    rate_period_seconds: float | None = None
    #: Count ``max_active_jobs`` and ``rate_limit`` PER ``jorb.lane`` instead
    #: of per queue (jorb_queue.lane_limits): fair-share lanes. It adds no
    #: limit of its own. None leaves it alone; False turns it off.
    lane_limits: bool | None = None
    #: The queue's per-owner pending limit (jorb_queue.max_pending_per_owner),
    #: written the same way. None leaves the row's value alone.
    max_pending_per_owner: int | None = None
    #: The circuit breaker (jorb_queue.circuit_*), written the same way: the
    #: failed attempts of one job class that open its circuit. None leaves the
    #: row's value alone (off unless an operator set one).
    circuit_failure_threshold: int | None = None
    #: Seconds of the rolling window those failures are counted in; unset:
    #: consecutive failures. None leaves the row's value alone.
    circuit_failure_window_seconds: int | None = None
    #: Seconds an open circuit holds its job class before one probe may run.
    #: None leaves the row's value alone.
    circuit_recovery_seconds: float | None = None
    #: Seconds a probe's lease lasts before another process may probe. None
    #: leaves the row's value alone.
    circuit_probe_lease_seconds: float | None = None
    client: JobClient = field(init=False)
    _workers: EmbeddedWorkers = field(init=False)
    #: What :meth:`schedule` declared, written by :meth:`sync_schedules`.
    _declared: list[ScheduleSpec] = field(default_factory=list, init=False)
    #: What :meth:`dag` declared, written by :meth:`sync_dags`.
    _dags: list[DeclaredDag] = field(default_factory=list, init=False)
    #: What :meth:`asset` declared, written by :meth:`sync_assets`.
    _assets: list[DeclaredAsset] = field(default_factory=list, init=False)
    #: What :meth:`provide` declared: the resources this process's workers on
    #: the queue inject (``hyperdjango.jobs.resources``).
    _resources: JobResources = field(default_factory=JobResources, init=False)

    def __post_init__(self) -> None:
        # JOB_ENGINE_DATABASE_URL moves an application's queues onto a jobs
        # database of their own: a queue handed the application's database
        # keeps its rows there instead (one shared handle per process). A
        # handle on any other database is the caller's choice, kept.
        self.db = jobs_database_for(self.db)
        self.client = JobClient(self.db)
        self._workers = EmbeddedWorkers(
            WorkerSettings(
                queue=(self.name,),
                workers=self.workers,
                poll_interval_seconds=self.poll_interval_seconds,
            ),
            database_url=self.db.url,
            monitor=self.monitor,
            monitor_interval_seconds=self.monitor_interval_seconds,
            scheduler_interval_seconds=self.scheduler_interval_seconds,
            resources=self._resources,
        )

    def provide(self, kind: type, provider: ResourceProvider) -> None:
        """Provide ``kind`` to the tasks this queue's workers in this process
        run: a task parameter annotated ``kind`` is injected with it when a
        job is claimed (``hyperdjango.jobs.resources``) -- never an argument,
        never stored. ``provider`` is the object itself, or a function or
        class building it (sync, ``async``, or a generator yielding it and
        closing it after the ``yield``), built once per process by
        :meth:`start_resources` and closed by :meth:`stop_resources`. The
        application's own ``app.provide`` types are injected too (read by
        :meth:`install`); this queue's win. A test replaces one with an
        instance: ``queue.provide(Warehouse, FakeWarehouse())``."""
        self._resources.provide(kind, provider)

    @property
    def resources(self) -> JobResources:
        """The resources this queue's workers inject (what :meth:`provide`
        declared, and the application's providers once installed)."""
        return self._resources

    async def start_resources(self) -> None:
        """Build every factory provider's resource, on the calling loop,
        once (``install(app)``'s startup does, before the workers start)."""
        await self._resources.start()

    async def stop_resources(self) -> None:
        """Close what the factories opened (``install(app)``'s shutdown does,
        after the workers drained)."""
        await self._resources.stop()

    async def enqueue(
        self,
        job_class: type[Job],
        *,
        priority: int = DEFAULT_PRIORITY,
        run_at: datetime | None = None,
        run_in_seconds: float | None = None,
        timeout_seconds: float | None = None,
        max_attempts: int | None = None,
        retry_delay_seconds: float | None = None,
        max_retry_delay_seconds: float | None = None,
        retry_backoff: float | None = None,
        retry_strategy: str | None = None,
        pending_key: str | None = None,
        idempotency_key: str | None = None,
        lane: str | None = None,
        tags: Mapping[str, TagValue] | None = None,
        app_version: str | None = None,
        capability: str | None = None,
        tenant: TenantRef | None | InheritTenant = InheritTenant.INHERIT,
        owner: str | None = None,
        after_commit: bool = True,
        using: Database | None = None,
        **job_kwargs: JSONValue,
    ) -> int:
        """Enqueue ``job_class`` with ``job_kwargs`` (its task's arguments,
        kept apart from these options) on this queue; its id. Each option is
        ``JobClient.enqueue``'s, with its meaning:

        * ``priority`` -- LOWER is MORE urgent (refused above the fleet's
          priority ceiling: no worker would claim it);
        * ``run_at`` (an aware instant) or ``run_in_seconds`` -- when it may
          run; ``timeout_seconds`` -- how long one attempt may run;
        * ``pending_key`` -- one queued row per key on the queue (a second
          enqueue while it waits raises ``PendingKeyHeld``);
          ``idempotency_key`` -- at most one job ever with the key (a repeat
          returns the existing job's id); ``lane`` -- the fair-share
          lane on a queue with lane limits;
        * ``tags`` -- labels the job is found by (``hyper jobs jobs list
          --tag``); ``app_version`` -- only a worker advertising it claims the
          job; ``capability`` -- only a worker advertising it claims the job;
        * ``owner`` -- whose pending work it is: past the queue's
          ``max_pending_per_owner`` the enqueue raises ``OwnerLimitExceeded``
          and writes nothing.

        ``retry_delay_seconds`` / ``max_retry_delay_seconds`` are seconds,
        fractional (0.05 is 50 ms), and ``retry_backoff`` the exponential
        strategy's multiplier; a retry option left None is the job class's
        declared setting, else the worker's default. The row
        rides the transaction this flow has open on the queue's database
        (``JobClient.enqueue``): ``using`` names the handle whose
        transaction it rides instead, ``after_commit=False`` writes it now,
        kept whatever the caller's transaction does. An argument for one of
        the task's resource parameters is refused by name
        (``ResourceArgumentRefused``): a resource is injected, not stored."""
        refuse_resource_arguments(
            job_name_of(job_class), job_class.typed_task(), job_kwargs
        )
        return await self.client.enqueue(
            job_name_of(job_class),
            queue=self.name,
            priority=priority,
            run_at=run_at,
            run_in_seconds=run_in_seconds,
            timeout_seconds=timeout_seconds,
            max_attempts=max_attempts,
            retry_delay_seconds=retry_delay_seconds,
            max_retry_delay_seconds=max_retry_delay_seconds,
            retry_backoff=retry_backoff,
            retry_strategy=retry_strategy,
            pending_key=pending_key,
            idempotency_key=idempotency_key,
            lane=lane,
            tags=None if tags is None else dict(tags),
            app_version=app_version,
            capability=capability,
            tenant=tenant,
            owner=owner,
            after_commit=after_commit,
            using=using,
            job_kwargs=job_kwargs,
        )

    async def enqueue_many(
        self,
        job_class: type[Job],
        calls: Sequence[Mapping[str, JSONValue]],
        *,
        max_attempts: int | None = None,
        retry_delay_seconds: float | None = None,
        max_retry_delay_seconds: float | None = None,
        retry_backoff: float | None = None,
        retry_strategy: str | None = None,
        tenant: TenantRef | None | InheritTenant = InheritTenant.INHERIT,
        run_in_seconds: float | None = None,
        owner: str | None = None,
        after_commit: bool = True,
        using: Database | None = None,
    ) -> list[int]:
        """One job of ``job_class`` per mapping of task arguments in
        ``calls``, written in ONE statement on the caller's transaction like
        :meth:`enqueue` (every row checked before any is written; the same
        ``after_commit`` / ``using``); their ids, in order. With ``owner``
        every row counts against that owner: the batch is admitted whole or
        refused whole (``OwnerLimitExceeded``)."""
        if not calls:
            return []
        name = job_name_of(job_class)
        target = job_class.typed_task()
        for kwargs in calls:
            refuse_resource_arguments(name, target, kwargs)
        return await self.client.enqueue_batch(
            [(name, dict(kwargs)) for kwargs in calls],
            queue=self.name,
            max_attempts=max_attempts,
            retry_delay_seconds=retry_delay_seconds,
            max_retry_delay_seconds=max_retry_delay_seconds,
            retry_backoff=retry_backoff,
            retry_strategy=retry_strategy,
            tenant=tenant,
            run_in_seconds=run_in_seconds,
            owner=owner,
            after_commit=after_commit,
            using=using,
        )

    def schedule(
        self,
        target: Scheduled,
        *,
        cron: str | None = None,
        every_seconds: float | None = None,
        anchor: datetime | None = None,
        name: str | None = None,
        args: Sequence[JSONValue] = (),
        kwargs: Mapping[str, JSONValue] | None = None,
        params: Mapping[str, JSONValue] | None = None,
        tenant: TenantRef | None = None,
        timezone: str = DEFAULT_TIMEZONE,
        priority: int = DEFAULT_PRIORITY,
        capability: str | None = None,
        max_active_runs: int = 1,
        jitter_seconds: int = 0,
        backfill_limit: int = 0,
        backpressure_threshold: int | None = 1000,
        disable_after_failures: int = 5,
        description: str | None = None,
    ) -> str:
        """Declare a recurring job on this queue -- ``target`` a Job subclass
        or a module-level async function, or a declared DAG (``@dag``) -- fired
        by exactly one of:

        * ``cron=``: a cron expression in ``timezone`` (five fields, or six
          with a SECONDS column at the end: ``"30 4 * * * 15"`` is 04:30:15);
        * ``every_seconds=``: any positive number of seconds (0.5, 90, 7 hours, two
          days), at the ticks ``anchor + k * every_seconds`` -- ``anchor`` an aware
          instant, the Unix epoch by default, so ``every_seconds=3600`` is on the
          hour (``hyperdjango.jobs.timing``).

        Each fired job is called with ``kwargs``, and with ``args`` bound to
        the task's parameters by position (the row stores arguments by name:
        a ``*args`` or positional-only parameter cannot take one, and is
        refused here, by name). It runs inside ``tenant`` (a TenantRef;
        default none -- a schedule has no request whose tenant it could
        inherit), at ``priority``, on a worker advertising ``capability``
        (None: any). ``name`` (default: the job's name and its timing) is the
        schedule's identity in ``jorb_schedule``; the declaration is written
        when the queue's workers start (:meth:`sync_schedules`) and fired once
        per tick across every process, as a job. Every option is a
        :class:`~hyperdjango.jobs.schedule_spec.ScheduleSpec` field -- the one
        shape the front's form and ``hyper jobs schedules add`` build too.
        Returns the name.

        A DAG target starts one run per tick: its logical instant the tick,
        its data interval from the previous tick, ``params`` its params (as
        ``trigger_dag(params=)``; no ``args``/``kwargs``), ``max_active_runs``
        counting the schedule's live runs; a tick fired by several schedulers
        is one run."""
        if tenant is not None and not isinstance(tenant, TenantRef):
            raise TypeError(
                f"tenant= takes a TenantRef or None, got {type(tenant).__name__}"
            )
        if isinstance(target, DeclaredDag):
            if args or kwargs:
                raise TypeError(
                    "a DAG schedule's runs take params by name: pass params=, not "
                    "args= or kwargs="
                )
            job_name: str | None = None
            dag_name: str | None = target.name
            # Each tick's run takes these as its params: refused now, by
            # name, when they do not satisfy the DAG's params type.
            run_params = target.check_params(params)
            job_arguments: dict[str, JSONValue] = {}
            label = target.name
        else:
            if params:
                raise TypeError(
                    "params= are a DAG run's; a job schedule's arguments are "
                    "args= / kwargs="
                )
            job_class = scheduled_class(target)
            job_name = job_name_of(job_class)
            dag_name = None
            job_arguments = named_arguments(target, job_class, args, kwargs or {})
            refuse_resource_arguments(job_name, job_class.typed_task(), job_arguments)
            run_params = {}
            label = job_name
        spec = ScheduleSpec(
            name=name or "",
            job_name=job_name,
            dag_name=dag_name,
            cron=cron,
            every_seconds=every_seconds,
            anchor=anchor,
            timezone=timezone,
            queue=self.name,
            kwargs=job_arguments,
            params=run_params,
            priority=priority,
            capability=capability,
            tenant=tenant,
            max_active_runs=max_active_runs,
            jitter_seconds=jitter_seconds,
            backfill_limit=backfill_limit,
            backpressure_threshold=backpressure_threshold,
            disable_after_failures=disable_after_failures,
            description=description,
        )
        if name is None:
            spec = replace(spec, name=f"{label}@{spec.timing.label()}")
        if any(d.name == spec.name for d in self._declared):
            raise ValueError(
                f"a schedule named {spec.name!r} is already declared on queue "
                f"{self.name!r}; pass name= to tell two schedules of one job apart"
            )
        self._declared.append(spec)
        return spec.name

    @property
    def declared(self) -> tuple[ScheduleSpec, ...]:
        """What :meth:`schedule` declared on this queue, in order."""
        return tuple(self._declared)

    async def sync_schedules(self) -> SyncReport:
        """Write every declared schedule to ``jorb_schedule`` (created,
        brought to its declaration, or left alone -- ``declared.sync_declared``)."""
        return await sync_declared(
            self.db, self._declared, priority_ceiling=self._workers.priority_ceiling
        )

    def dag(self, declared: DeclaredDag) -> DeclaredDag:
        """Declare the DAG ``declared`` (``@dag``) on this queue: written to
        ``jorb_dag_definition`` when the queue starts (:meth:`sync_dags`), its
        runs' jobs on this queue unless a node names another. Answers it, so
        ``queue.dag`` can decorate an ``@dag`` too."""
        if not isinstance(declared, DeclaredDag):
            raise TypeError(f"queue.dag() takes an @dag declaration, got {declared!r}")
        if any(d.name == declared.name for d in self._dags):
            raise ValueError(
                f"DAG {declared.name!r} is already declared on queue {self.name!r}"
            )
        self._dags.append(declared)
        return declared

    @property
    def declared_dags(self) -> tuple[DeclaredDag, ...]:
        """What :meth:`dag` declared on this queue, in order."""
        return tuple(self._dags)

    async def sync_dags(self) -> SyncReport:
        """Write every DAG declared on this queue to ``jorb_dag_definition``
        (created, brought to its declaration, or left alone --
        ``declared.sync_dag_definitions``)."""
        return await sync_dag_definitions(self.db, self._dags, queue=self.name)

    def asset(self, declared: DeclaredAsset) -> DeclaredAsset:
        """Declare the asset ``declared`` (``@asset`` / ``external_asset``) on
        this queue: written -- with every ``@asset_check`` on it -- to
        ``jorb_asset`` when the queue starts (:meth:`sync_assets`), its
        materializer and check jobs enqueued here. Answers it, so
        ``queue.asset`` can decorate an ``@asset`` too."""
        if not isinstance(declared, DeclaredAsset):
            raise TypeError(
                f"queue.asset() takes an @asset declaration, got {declared!r}"
            )
        if any(a.key == declared.key for a in self._assets):
            raise ValueError(
                f"asset {declared.key!r} is already declared on queue {self.name!r}"
            )
        self._assets.append(declared)
        return declared

    @property
    def declared_assets(self) -> tuple[DeclaredAsset, ...]:
        """What :meth:`asset` declared on this queue, in order."""
        return tuple(self._assets)

    async def sync_assets(self) -> AssetSyncReport:
        """Write every asset declared on this queue, with its checks, to
        ``jorb_asset`` (created, brought to its declaration, or left alone --
        ``asset_store.sync_assets``). The graph it leaves is checked first:
        a dependency on an undeclared asset, a mapping its two sides cannot
        carry or a cycle is refused by name and writes nothing."""
        checks = [
            check
            for declared in self._assets
            for check in asset_registry.checks_of(declared.key)
        ]
        return await sync_assets(self.db, self._assets, checks, queue=self.name)

    async def materialize(
        self,
        *targets: DeclaredAsset | str,
        partition: str | None = None,
    ) -> int:
        """Start ONE run materializing ``targets`` (declared assets or their
        keys; checks included) for ``partition`` (``asset_runs.materialize_assets``);
        the run's id. Written in the caller's open transaction, like
        :meth:`enqueue`."""
        keys = [t.key if isinstance(t, DeclaredAsset) else t for t in targets]
        created = await materialize_assets(self.client, keys, partition=partition)
        return created.dag_id

    async def backfill_assets(
        self,
        *targets: DeclaredAsset | str,
        max_active_runs: int = 1,
        start: datetime | None = None,
        end: datetime | None = None,
        partitions: Sequence[str] | None = None,
        missing_only: bool = False,
        stale_only: bool = False,
    ) -> int:
        """Backfill ``targets`` over their partitions -- ``partitions``, the
        time windows starting in ``[start, end]``, or every one -- at most
        ``max_active_runs`` runs live, only the missing or stale ones when
        asked (``backfills.create_asset_backfill``); the backfill's id."""
        keys = [t.key if isinstance(t, DeclaredAsset) else t for t in targets]
        return await create_asset_backfill(
            self.client,
            keys,
            max_active_runs=max_active_runs,
            start=start,
            end=end,
            partitions=partitions,
            missing_only=missing_only,
            stale_only=stale_only,
            created_by=SYSTEM_ACTOR,
        )

    async def trigger(
        self,
        target: DeclaredDag | str,
        *,
        params: Mapping[str, JSONValue] | None = None,
        logical_at: datetime | None = None,
    ) -> DagRunCreated:
        """Start a run of the declared DAG ``target`` (it, or its name) and
        answer it (``JobClient.trigger_dag``'s ``DagRunCreated``: the run's
        ``dag_id`` and whether this call created it): ``params`` its input,
        ``logical_at`` the instant it is for (default now); a trigger for an
        instant that already has a run answers that run. Params that do not
        satisfy the DAG's declared params type are refused by name
        (``DagParamsInvalid``). Written in the caller's open transaction, like
        :meth:`enqueue`."""
        name = target.name if isinstance(target, DeclaredDag) else target
        return await self.client.trigger_dag(
            name, params=None if params is None else dict(params), logical_at=logical_at
        )

    async def backfill(
        self,
        target: DeclaredDag | str,
        *,
        start: datetime,
        end: datetime,
        max_active_runs: int = 1,
        schedule: str | None = None,
        params: Mapping[str, JSONValue] | None = None,
    ) -> int:
        """Backfill the declared DAG ``target`` over the ticks of its
        schedule in ``[start, end]`` -- at most ``max_active_runs`` of its runs
        live at once, created by the scheduler's passes as earlier ones end,
        a tick that already has a run passed over -- and answer the
        backfill's id (``hyperdjango.jobs.backfills``). ``schedule`` names the
        timetable when the DAG has several; ``params`` default to the
        schedule's kwargs."""
        name = target.name if isinstance(target, DeclaredDag) else target
        return await create_backfill(
            self.client,
            name,
            start=start,
            end=end,
            max_active_runs=max_active_runs,
            schedule=schedule,
            params=params,
            created_by=SYSTEM_ACTOR,
        )

    async def fire_schedule(self, name: str) -> int:
        """Fire the schedule ``name`` on this queue now, as its next tick
        would be fired -- once, under the scheduler's row lock, then on to its
        following tick: an operator's "run it now", and how a test drives a
        declared schedule. The id of the job that runs it now: the one this
        firing made, or -- when the schedule runs one job at a time and one is
        already in flight -- that one (for a DAG schedule, the run's id). A schedule that is not on this queue,
        or is paused, or whose backpressure or circuit breaker held the firing
        with nothing in flight, is refused by name."""
        api = AdminAPI(self.db, priority_ceiling=self._workers.priority_ceiling)
        row = await api.get_schedule(name)
        if row is None or row["queue"] != self.name:
            raise LookupError(
                f"no schedule {name!r} on queue {self.name!r} (declared ones are "
                "written when the queue starts: sync_schedules)"
            )
        try:
            fired = await api.run_schedule_now(name)
        except ValueError as exc:  # paused, or held: refused by name
            raise LookupError(str(exc)) from exc
        return int(fired["dag_id"] if row["dag_name"] is not None else fired["job_id"])

    def on_idle(
        self, name: str, job: Callable[[], Awaitable[None]], *, every_seconds: float
    ) -> None:
        """Run ``job`` on an idle worker of this queue at most once per
        ``every_seconds`` in this process (``EmbeddedWorkers.on_idle``)."""
        self._workers.on_idle(name, job, every_seconds=every_seconds)

    def start(self) -> None:
        """Start this process's workers (and their scheduler and monitor).
        A queue whose factory providers have not been built is refused
        (:class:`~hyperdjango.jobs.resources.ResourcesNotStarted`): await
        :meth:`start_resources` first (``install(app)``'s startup does)."""
        if self._resources.needs_start:
            raise ResourcesNotStarted(
                f"queue {self.name!r} provides "
                f"{', '.join(k.__qualname__ for k in self._resources.provided())} "
                "through factories that have not been built: await "
                "queue.start_resources() before queue.start()"
            )
        self._workers.start()
        install_authority(AuthorityRole.JOB_QUEUE, self)
        if self.scheduler_interval_seconds is not None:
            install_authority(AuthorityRole.JOB_SCHEDULER, self)

    def stop(self, timeout: float | None = None) -> None:
        self._workers.stop(timeout)

    @property
    def readiness(self) -> QueueReadiness:
        """The names :meth:`install` reports this queue under: the queue's
        own name, ``<queue>.workers`` and ``<queue>.housekeeping``
        (:func:`~hyperdjango.jobs.embed.readiness_names`)."""
        return readiness_names(self.name)

    def is_running(self) -> bool:
        """Workers alive AND the housekeeping thread alive: the queue's own
        readiness (``<queue>``)."""
        return self._workers.is_running()

    def workers_are_running(self) -> bool:
        """This process's workers on the queue are started and alive -- a
        queue whose workers died runs nothing it is handed. One half of
        :meth:`is_running`, reported as ``<queue>.workers``."""
        return self._workers.workers_are_running()

    def housekeeping_is_running(self) -> bool:
        """The housekeeping thread -- the one that fires due schedules (when
        ``scheduler_interval_seconds`` is set) and runs the monitor's sweeps -- is
        alive: the other half of :meth:`is_running`, reported as
        ``<queue>.housekeeping``."""
        return self._workers.housekeeping_is_running()

    async def sync_controls(self) -> QueueControlOutcome | None:
        """Write the controls this queue declares (its concurrency, rate limit
        and lane scope, the per-owner limit and the circuit breaker) to its
        ``jorb_queue`` row -- the one every process's enqueue and claim read --
        through :meth:`~hyperdjango.jobs.admin_api.AdminAPI.set_queue_control`,
        the write and the validation ``hyper jobs queues limits`` and ``PATCH
        /api/queues/{queue}/limits`` use (a value it refuses is refused here,
        by name, before the workers start). Fields left None are not touched;
        with none declared nothing is written and None is returned, else the
        row. Run at every start (:meth:`install`): a declared value replaces
        what an operator set at run time since the last start."""
        options: dict[str, int | float | bool] = {}
        if self.max_active_jobs is not None:
            options["max_active_jobs"] = self.max_active_jobs
        if self.rate_limit is not None:
            options["rate_limit"] = self.rate_limit
        if self.rate_period_seconds is not None:
            options["rate_period_seconds"] = self.rate_period_seconds
        if self.lane_limits is not None:
            options["lane_limits"] = self.lane_limits
        if self.max_pending_per_owner is not None:
            options["max_pending_per_owner"] = self.max_pending_per_owner
        if self.circuit_failure_threshold is not None:
            options["circuit_failure_threshold"] = self.circuit_failure_threshold
        if self.circuit_failure_window_seconds is not None:
            options["circuit_failure_window_seconds"] = (
                self.circuit_failure_window_seconds
            )
        if self.circuit_recovery_seconds is not None:
            options["circuit_recovery_seconds"] = self.circuit_recovery_seconds
        if self.circuit_probe_lease_seconds is not None:
            options["circuit_probe_lease_seconds"] = self.circuit_probe_lease_seconds
        if not options:
            return None
        api = AdminAPI(self.db, priority_ceiling=self._workers.priority_ceiling)
        return await api.set_queue_control(self.name, **options)

    async def _start_on_startup(self) -> None:
        # The application connects its own database; a jobs database of its
        # own (jobs_database_for) is this queue's to connect -- idempotent,
        # so the queues sharing it connect it once.
        if not self.db.is_connected:
            await self.db.connect()
        await self.sync_controls()
        # Assets first (a run materializing them is built from their rows),
        # then DAGs before schedules: a DAG schedule's first tick builds its
        # run from the definition row.
        await self.sync_assets()
        await self.sync_dags()
        await self.sync_schedules()
        # The engine's series (backlog, in flight, stuck, workers live, ...)
        # on the app's /metrics: queries over the shared tables, so one set
        # per process, bound to the database the queues are on.
        register_jobs_collectors(self.db, replace=True)
        # The resources before the workers that inject them.
        await self._resources.start()
        self.start()

    def install(self, app: HyperApp) -> None:
        """Declared DAGs and schedules written, the engine's metrics on the app's
        scrape and workers started with ``app`` (in that order), readiness
        reported under :attr:`readiness` (the queue, ``<queue>.workers``,
        ``<queue>.housekeeping``), stopped by its shutdown sequence.

        The application also serves every job class's own HTTP endpoint
        (``Job.web``, at ``/jobs/web/<job_name>`` behind the class's
        ``web_permission`` -- :mod:`hyperdjango.jobs.job_web`), its context
        on this queue's database. Every queue an application installs mounts
        the same routes; they must share one jobs database.

        The resources :meth:`provide` declared are built at startup, before
        the workers start, and closed after the shutdown sequence drained
        them; a type only the application provides (``app.provide``, the
        route providers) is injected too -- one mapping of type to object,
        this queue's own winning."""
        self._resources.services = app.get_service
        declared = declared_resources(app)
        declared.by_queue[self.name] = self._resources
        app.provide(DeclaredResources, declared)
        app.on_startup(self._start_on_startup)
        app.on_shutdown(self.stop_resources, after_task_drain=True)
        self._workers.report_readiness(app)
        install_job_web(app, BoundDatabase(self.db))


__all__ = ["JobQueue", "job_name_of", "named_arguments"]
