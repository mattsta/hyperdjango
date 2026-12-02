"""The job engine's workers inside an application process.

``hyper jobs worker`` is a process of its own; an application that wants
its queue staffed by the process that serves it runs the same fleet here::

    from hyperdjango.jobs.config import WorkerSettings
    from hyperdjango.jobs.embed import EmbeddedWorkers

    RATING = EmbeddedWorkers(
        WorkerSettings(queue=("marketplace.rating",), workers=2,
                       jobs=("services.marketplace.jobs",)),
    )
    RATING.install(app)

``install`` starts the fleet in the application's startup, reports it
through the application's readiness route (:meth:`EmbeddedWorkers.report_readiness`:
each queue it serves under the queue's own name, and its two halves as
``<queue>.workers`` and ``<queue>.housekeeping`` -- a fleet whose workers
died fails the probe instead of a green process that runs no jobs), and the
application's one shutdown sequence stops it with every other started worker
owner (``hyperdjango.tasks.track_started_workers``) -- bounded by
``JOB_ENGINE_SHUTDOWN_TIMEOUT_SECONDS``, each worker finishing the job it is running. The
fleet is :class:`~hyperdjango.jobs.fleet.Fleet` itself, started without the stop
signals the command installs: the application owns the process's signals.

Every setting is a :class:`~hyperdjango.jobs.config.WorkerSettings` field, as for the
command. Three are the command's alone and refused here rather than ignored:
``path`` (an application's import path is its own, not a worker setting),
``isolation = "processes"`` (an embedded fleet is threads of the
application's process, which its server owns) and a priority ceiling outside
the column's range. The ceiling defaults to the platform's, the version to
none. A monitor policy whose liveness grace is under two of the settings'
heartbeats is refused too: the in-process monitor would read the fleet's own
live workers as dead and take their running jobs.
"""

from __future__ import annotations

import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from hyperdjango.conf import get_setting
from hyperdjango.logging import logger
from hyperdjango.provisioning import is_provisioning
from hyperdjango.tasks import track_started_workers, untrack_started_workers
lazy from hyperdjango.app import HyperApp

from .config import (
    DEFAULT_CONFIG_PATH,
    WorkerSettings,
    check_grace_covers_heartbeat,
    load_deployment_config,
)
from .db import (
    jobs_database_url,
)
from .enqueue_rules import DEFAULT_PRIORITY_CEILING, check_priority_range
from .fleet import Fleet, WorkerPlan
from .housekeeping import HousekeepingDemand, HousekeepingLease, acquire_housekeeping
from .idle import IdleJobs
from .monitor import MonitorPolicy, policy_of
from .pj import resolve_app_version
from .resources import JobResources

#: WorkerSettings.sys_path's default: the one value an embedded fleet accepts.
_DEFAULT_SYS_PATH: tuple[str, ...] = WorkerSettings().sys_path


class EmbeddingRefused(ValueError):
    """A worker setting an embedded fleet cannot honour, or no database."""


def configured_monitor_policy() -> MonitorPolicy:
    """The monitor policy an embedded fleet sweeps by when none is given: the
    deployment's ``[monitor]`` table and its liveness threshold -- its
    jobs.toml at the default path (``./jobs.toml``) when one is there, under
    the JOBS_* environment (``JOBS_MONITOR_<FIELD>``,
    ``JOBS_LIVENESS_GRACE_SECONDS``) -- read the way ``hyper jobs monitor``
    reads them, so a dedicated monitor and an embedded one sweep alike and one
    threshold is acted on and reported by every process. A queue may set its
    own policy (``JobQueue(monitor=MonitorPolicy(...))``)."""
    deployment = load_deployment_config(DEFAULT_CONFIG_PATH, named=False)
    return policy_of(
        deployment.monitor, liveness_grace_seconds=deployment.liveness_grace_seconds
    )


def configured_worker_count() -> int:
    """Workers per queue an application's queue starts when none is given:
    the deployment's ``[worker] workers`` -- ``JOBS_WORKER_WORKERS``, else
    ``./jobs.toml``, else the default -- the count ``hyper jobs worker``
    starts, so a queue's capacity does not depend on which process staffs
    it."""
    deployment = load_deployment_config(DEFAULT_CONFIG_PATH, named=False)
    return deployment.worker.workers


def configured_monitor_interval() -> float:
    """Seconds between an embedded monitor's sweeps when none is given: the
    deployment's ``[monitor] monitor_interval_seconds`` --
    ``JOBS_MONITOR_MONITOR_INTERVAL_SECONDS``, else ``./jobs.toml``, else the
    default -- read as ``hyper jobs monitor`` reads it, so the one key sets
    both monitors' cadence."""
    deployment = load_deployment_config(DEFAULT_CONFIG_PATH, named=False)
    return deployment.monitor.monitor_interval_seconds


def configured_scheduler_interval() -> float:
    """Seconds between an embedded scheduler's passes when none is given: the
    deployment's ``[scheduler] scheduler_interval_seconds`` --
    ``JOBS_SCHEDULER_SCHEDULER_INTERVAL_SECONDS``, else ``./jobs.toml``, else
    the default -- read as ``hyper jobs scheduler`` reads it."""
    deployment = load_deployment_config(DEFAULT_CONFIG_PATH, named=False)
    return deployment.scheduler.scheduler_interval_seconds


@dataclass(frozen=True, slots=True)
class QueueReadiness:
    """The readiness checks a job queue is reported under -- the platform's
    rule (:func:`readiness_names`), so an application never spells them."""

    #: The queue's own name: workers alive AND housekeeping alive.
    queue: str
    #: ``<queue>.workers``: the worker threads on the queue are alive.
    workers: str
    #: ``<queue>.housekeeping``: the thread that runs the scheduler and the
    #: monitor for the queue's database is alive.
    housekeeping: str


def readiness_names(queue: str) -> QueueReadiness:
    """The readiness names of job queue ``queue``: the queue's own name, and
    ``<queue>.workers`` / ``<queue>.housekeeping`` for its two halves. The
    name ``task_queue`` is the in-process task queue's, never a job queue's."""
    return QueueReadiness(
        queue=queue, workers=f"{queue}.workers", housekeeping=f"{queue}.housekeeping"
    )


# eq=False: an owner is itself -- hashed by identity, as the shutdown path's
# WeakSet of started owners needs -- never equal to another with equal settings.
@dataclass(slots=True, weakref_slot=True, eq=False)
class EmbeddedWorkers:
    """A job engine fleet run as threads of an application process.

    ``start()`` / ``stop()`` / ``is_running()``, and :meth:`install` to wire
    all three into an application. Startable again after a stop (a new
    fleet each time). Thread-safe.
    """

    settings: WorkerSettings
    #: The database the workers use; empty: the jobs database
    #: (``db.jobs_database_url()``: JOB_ENGINE_DATABASE_URL, else the platform's),
    #: as the command's default.
    database_url: str = ""
    #: The monitor's sweeps -- timeouts, dead workers, stuck claims,
    #: stranded waiters, retention -- run every ``monitor_interval_seconds`` seconds
    #: on the housekeeping thread of this fleet's database
    #: (``hyperdjango.jobs.housekeeping``: one per database per process,
    #: shared by every fleet on it, the shortest interval asked winning), so
    #: jobs a crashed process held are recovered without a monitor process.
    #: None: a ``hyper jobs monitor`` process does it (it may run beside
    #: this; every sweep is safe with concurrent monitors).
    monitor: MonitorPolicy | None = field(default_factory=configured_monitor_policy)
    #: Default: the deployment's ``[monitor] monitor_interval_seconds``
    #: (:func:`configured_monitor_interval`).
    monitor_interval_seconds: float = field(default_factory=configured_monitor_interval)
    #: Seconds between passes of the scheduler on that thread: every due
    #: schedule (``jorb_schedule``, the declared ones and any an operator
    #: added) fires, once per tick across every process. None: a
    #: ``hyper jobs scheduler`` process fires them. Default: the deployment's
    #: ``[scheduler] scheduler_interval_seconds``
    #: (:func:`configured_scheduler_interval`).
    scheduler_interval_seconds: float | None = field(
        default_factory=configured_scheduler_interval
    )
    #: The resources its workers inject into a task's resource parameters
    #: (``hyperdjango.jobs.resources``): the owning queue's. None: none.
    resources: JobResources | None = None
    _fleet: Fleet | None = field(default=None, init=False)
    #: This fleet's lease on its database's housekeeping; None when it asks
    #: for neither a scheduler nor a monitor, or is not started.
    _housekeeping: HousekeepingLease | None = field(default=None, init=False)
    #: Registered with on_idle; handed to every fleet this starts outside a
    #: provisioning command.
    _idle: IdleJobs = field(default_factory=IdleJobs, init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)

    @property
    def queues(self) -> tuple[str, ...]:
        """The queues this fleet serves, each once, in declared order."""
        return tuple(dict.fromkeys(self.settings.queue))

    @property
    def name(self) -> str:
        """The fleet's name in log lines: the queues it serves."""
        return ",".join(self.queues)

    @property
    def runs_housekeeping(self) -> bool:
        """This fleet asks for a scheduler or a monitor, so a housekeeping
        thread runs for it while it is started."""
        return self.monitor is not None or self.scheduler_interval_seconds is not None

    def __post_init__(self) -> None:
        if self.settings.sys_path != _DEFAULT_SYS_PATH:
            raise EmbeddingRefused(
                f"WorkerSettings.sys_path={self.settings.sys_path!r} is the command's: "
                "an embedded fleet imports job classes from the application's "
                "own import path (name their packages in WorkerSettings.jobs)"
            )
        if self.settings.isolation != "threads":
            raise EmbeddingRefused(
                f"WorkerSettings.isolation={self.settings.isolation!r} is the "
                "command's: an embedded fleet's workers are threads of the "
                "application process, which its server owns (its signals, its "
                "lifetime). For a worker per process, run `hyper jobs worker "
                "--isolation processes` beside the application"
            )
        ceiling = self.settings.priority_ceiling
        if ceiling is not None:
            check_priority_range(ceiling, "WorkerSettings.priority_ceiling")
        if self.monitor is not None:
            # Both numbers are this object's: its workers beat at the
            # settings' cadence and its own in-process monitor judges them by
            # the policy's grace. A grace the beat cannot cover makes the
            # monitor take running jobs from the fleet's own live workers.
            try:
                check_grace_covers_heartbeat(
                    self.monitor.liveness_grace_seconds,
                    self.settings.heartbeat_interval_seconds,
                    "EmbeddedWorkers",
                )
            except ValueError as exc:
                raise EmbeddingRefused(str(exc)) from exc

    @property
    def priority_ceiling(self) -> int:
        """The ceiling this fleet's workers claim under (and a schedule's
        firing is checked against)."""
        ceiling = self.settings.priority_ceiling
        return DEFAULT_PRIORITY_CEILING if ceiling is None else ceiling

    def _fleet_for(self, url: str, *, idle_jobs: IdleJobs) -> Fleet:
        settings = self.settings
        queues = self.queues
        priority_ceiling = (
            DEFAULT_PRIORITY_CEILING
            if settings.priority_ceiling is None
            else settings.priority_ceiling
        )
        count = settings.workers
        return Fleet(
            plan=WorkerPlan.from_settings(
                settings,
                database_url=url,
                priority_ceiling=priority_ceiling,
                app_version=resolve_app_version(settings.app_version, None),
                total_workers=count * len(queues),
            ),
            queues=queues,
            workers_per_queue=count,
            idle_jobs=idle_jobs,
            resources=self.resources,
        )

    def start(self) -> None:
        """Start the fleet; a no-op while one is running.

        Inside a provisioning command (``hyper setup``'s seed:
        :func:`~hyperdjango.provisioning.is_provisioning`) the workers start --
        they drain what the seed enqueues -- but no housekeeping is asked for:
        firing the deployment's due schedules, the monitor's sweeps and the
        idle jobs (:meth:`on_idle` -- a change feed's drain, a sweep, a fold
        every few seconds) are the serving processes' clock-driven work, never
        a setup run's. An idle job ran in a seed's boot whenever the boot
        outlived its interval, so what a seed wrote depended on how fast the
        host ran it."""
        url = jobs_database_url(self.database_url)
        if not url:
            raise EmbeddingRefused(
                "no database for the embedded workers: set DATABASE_URL (or "
                "HYPER_DATABASE_URL), or JOB_ENGINE_DATABASE_URL for a jobs "
                "database of its own, or pass database_url="
            )
        provisioning = is_provisioning()
        with self._lock:
            if self._fleet is not None:
                return
            fleet = self._fleet = self._fleet_for(
                url, idle_jobs=IdleJobs() if provisioning else self._idle
            )
        # On the application's shutdown path BEFORE a thread exists: owning
        # workers is what puts an owner there, not a hook an app remembers,
        # and no failure past this point leaves a fleet nobody stops.
        track_started_workers(self)
        try:
            fleet.start()
            if not provisioning:
                lease = acquire_housekeeping(
                    url,
                    HousekeepingDemand(
                        scheduler_interval_seconds=self.scheduler_interval_seconds,
                        priority_ceiling=fleet.plan.priority_ceiling,
                        monitor=self.monitor,
                        monitor_interval_seconds=self.monitor_interval_seconds,
                        name=self.name,
                    ),
                )
                with self._lock:
                    self._housekeeping = lease
        except BaseException:  # blind-except: a failure starting the threads stops the ones already started, then propagates
            self.stop()
            raise
        logger.info(
            "Embedded jobs fleet {} started: {} worker(s) on {}{}",
            self.name,
            fleet.planned,
            ", ".join(fleet.queues),
            " (provisioning: no scheduler, monitor or idle jobs in this process)"
            if provisioning and (self.runs_housekeeping or self._idle.names())
            else "",
        )

    def idle_job_names(self) -> tuple[str, ...]:
        """The idle jobs the running fleet runs: every one registered with
        :meth:`on_idle`, or none when the fleet was started inside a
        provisioning command or is not started."""
        fleet = self._fleet
        return () if fleet is None else fleet.idle_jobs.names()

    def is_running(self) -> bool:
        """True while started, every worker is alive and the housekeeping
        thread is (the readiness check :meth:`install` registers): a fleet
        whose schedules have stopped firing is not ready either."""
        fleet = self._fleet
        housekeeping = self._housekeeping
        return (
            fleet is not None
            and fleet.is_running()
            and (housekeeping is None or housekeeping.is_running())
        )

    def workers_are_running(self) -> bool:
        """True while started and every worker is alive (the fleet half of
        :meth:`is_running`)."""
        fleet = self._fleet
        return fleet is not None and fleet.is_running()

    def housekeeping_is_running(self) -> bool:
        """True while started and the housekeeping thread this fleet asked
        for -- the one that runs the scheduler and the monitor -- is alive
        (the housekeeping half of :meth:`is_running`). False for a fleet that
        asks for neither (:attr:`runs_housekeeping`), which has no such half."""
        housekeeping = self._housekeeping
        return housekeeping is not None and housekeeping.is_running()

    def stop(self, timeout: float | None = None) -> None:
        """Stop every worker after the job it is running, waiting at most
        ``timeout`` seconds per worker (default ``JOB_ENGINE_SHUTDOWN_TIMEOUT_SECONDS``,
        the job engine's own bound -- a task-queue setting does not govern
        durable jobs).
        A no-op when not started."""
        with self._lock:
            fleet, self._fleet = self._fleet, None
            housekeeping, self._housekeeping = self._housekeeping, None
        if fleet is None:
            return
        untrack_started_workers(self)
        fleet.request_stop()
        bound = (
            timeout
            if timeout is not None
            else float(get_setting("JOB_ENGINE_SHUTDOWN_TIMEOUT_SECONDS"))
        )
        if housekeeping is not None:
            housekeeping.release(bound)
        outcome = fleet.wait(bound)
        still = sum(1 for m in fleet.members if m.thread.is_alive())
        if still or outcome.abandoned_job_threads:
            logger.warning(
                "Embedded jobs fleet {} stopped with {} worker(s) still "
                "finishing a job and {} abandoned job thread(s); the monitor "
                "reclaims what they hold if the process exits first",
                self.name,
                still,
                outcome.abandoned_job_threads,
            )

    def on_idle(
        self, name: str, job: Callable[[], Awaitable[None]], *, every_seconds: float
    ) -> None:
        """Run ``job`` on an idle worker of this fleet at most once per
        ``every_seconds`` in this process (``hyperdjango.jobs.idle``): housekeeping a
        subsystem owes its rows, wherever its queue's workers run. Safe to
        register before or after :meth:`start`."""
        self._idle.register(name, job, every_seconds=every_seconds)

    async def _start_on_startup(self) -> None:
        self.start()

    def report_readiness(self, app: HyperApp) -> None:
        """Report this fleet through ``app``'s readiness route, by the
        platform's rule (:func:`readiness_names`): for each queue it serves,
        ``<queue>`` (:meth:`is_running`), ``<queue>.workers``
        (:meth:`workers_are_running`) and, when it runs housekeeping,
        ``<queue>.housekeeping`` (:meth:`housekeeping_is_running`)."""
        for queue in self.queues:
            names = readiness_names(queue)
            app.add_health_check(names.queue, self.is_running)
            app.add_health_check(names.workers, self.workers_are_running)
            if self.runs_housekeeping:
                app.add_health_check(names.housekeeping, self.housekeeping_is_running)

    def install(self, app: HyperApp) -> None:
        """Start with ``app``, report through its readiness route
        (:meth:`report_readiness`), stop with its shutdown sequence."""
        app.on_startup(self._start_on_startup)
        self.report_readiness(app)


__all__ = ["EmbeddedWorkers", "EmbeddingRefused", "QueueReadiness", "readiness_names"]
