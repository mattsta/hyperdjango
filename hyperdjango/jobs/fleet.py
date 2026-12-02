"""The worker fleet: ``hyper jobs worker``'s workers as threads of ONE process.

Each worker is a :class:`~hyperdjango.jobs.pj.Worker` on its own event loop on its
own thread: one queue, one job at a time, its own registry row and
heartbeat, exactly as before. What changed is what holds them. The launcher
used to fork a process per worker; on the free-threaded interpreter the
workers run in parallel as threads, and a fleet is one process:

- one interpreter and one import of the application's job modules, where
  every worker process paid both (a 24-worker fleet held 2.25 GB resident
  and opened 96 database backends; see docs/SCALE.md "Sizing");
- one database pool every worker shares, one LISTEN connection for all of
  them (``hyperdjango.listen`` fans each NOTIFY out to every worker loop);
- one :class:`~hyperdjango.jobs.pj.JobClassResolver`: a class is located once per
  process, and ``--reload`` re-imports a changed module once;
- a stop reaches every worker AT ONCE: the main thread's signal handler asks
  each worker to stop and wakes the ones parked between polls, where a
  forked worker used to notice a forwarded SIGTERM at its next poll.

What a process boundary gives and a thread does not is isolation: in a
thread fleet a job that crashes the interpreter (a segfault in an extension,
``os._exit``, an OOM kill) takes the whole fleet down, memory one job leaks
is the fleet's, and module-level state in job code is shared by every
worker. ``[worker] isolation = "processes"`` (``--isolation processes``)
keeps the process boundary instead: :class:`ProcessFleet` runs each worker
as an OS process of its own (``hyperdjango.jobs.fleet_member``: a thread
fleet of one, on its own pool) and this process supervises them -- a process
that dies is reported and restarted with backoff, and the job it was running
is recovered by the monitor as any lost worker's is (its heartbeat stops).
It pays what the thread fleet saves: an interpreter, an import of the job
modules and a pool per worker (docs/SCALE.md "Sizing" has both measured).
An embedded fleet (``hyperdjango.jobs.embed``) is threads only: the
application server owns its process.

Signals: SIGTERM and SIGINT both mean "stop": every worker finishes the job
it is running and claims nothing more, then the fleet exits 0. They are
handled on the main thread, which is the only thread a POSIX signal reaches
in Python; the handlers are installed before the first worker starts, so a
stop that lands while the fleet is still coming up starts no further worker
and stops the ones already started. A process fleet forwards the stop to
every worker process as SIGTERM, which each handles exactly this way, and
exits once every one has ended -- the same drain, one job per worker.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import os
import platform
import selectors
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import FrameType
from typing import Annotated, Final

from hyperdjango.appload import NotAHyperApp, load_app
from hyperdjango.backoff import exponential, jitter
from hyperdjango.command_config import (
    MASKED,
    CommandConfigError,
    Configured,
    render_toml,
    toml_value,
)
from hyperdjango.commands import command
from hyperdjango.conf import get_setting
from hyperdjango.logging import logger
from hyperdjango.native import fast_json_dumps, fast_json_loads
from hyperdjango.threadstart import (
    BlockingOffloader,
    isolate_default_executor,
    platform_thread,
)
from hyperdjango.types import JSONObject
from hyperdjango.urlsafe import redact_url_password

from . import __version__, db, schema
from .attempt_logs import install_capture
from .commandline import GROUP, JobsOptions
from .config import (
    ANY_IMPORTABLE_JOB,
    COMMAND_TABLES,
    DEFAULT_CONFIG_PATH,
    KNOWN_TOP_LEVEL_KEYS,
    ConfigError,
    WorkerSettings,
    deployment_sources,
    load_deployment_config,
)
from .enqueue_rules import check_priority_range
from .idle import IdleJobs
from .metrics import (
    FLEET_DIED_PROCESS,
    FLEET_DIED_THREAD,
    FLEET_WORKER_DEATHS,
    FLEET_WORKER_RESTARTS,
)
from .pj import JobClassResolver, Worker, resolve_app_version
from .resources import JobResources, declared_resources

#: The signals a fleet treats as "stop gracefully". SIGINT is here too: a
#: Ctrl-C is an operator asking the fleet to stop, and a KeyboardInterrupt
#: raised into whichever frame the main thread was in would cancel nothing
#: the workers are doing while leaving the supervisor in an unknown state.
STOP_SIGNALS: Final = (signal.SIGTERM, signal.SIGINT)


#: Threads in each worker's own DB executor: the most statements one worker
#: has in flight at once. A worker is one job flow plus its heartbeat (two),
#: and the rest is room for job code that awaits several statements together.
#: Threads are started on demand, so an idle worker holds one.
DB_THREADS_PER_WORKER: Final = 4

#: Pool connections beyond the workers' DB threads: the synchronous jobs' own
#: per-call connections and the fleet's startup preflight.
POOL_HEADROOM: Final = 8

#: The platform's ceiling on one pool (settings POOL_SIZE's maximum).
POOL_MAX: Final = 1024


def fleet_pool_size(workers: int) -> int:
    """The one pool every worker of a fleet of ``workers`` shares: room for
    every worker's DB threads, the headroom, and no more than a pool may be.

    Connections open on demand, so a fleet that is mostly parked holds a few
    whatever this says; the size is what it may reach when every worker is
    mid-statement at once, and below it statements wait for a connection
    instead of running. A worker process of a process fleet holds one worker
    and so a pool of ``fleet_pool_size(1)`` of its own.
    """
    return min(workers * DB_THREADS_PER_WORKER + POOL_HEADROOM, POOL_MAX)


@dataclass(frozen=True, slots=True)
class WorkerPlan:
    """What every worker of one fleet is started with, but its queue and index.

    One value for the whole fleet, so a setting cannot reach some workers and
    not others: the priority ceiling and the app version were each once
    dropped on the way to the workers, which then ran at the defaults while
    the operator's command line said otherwise.
    """

    database_url: str
    capabilities: tuple[str, ...]
    priority_ceiling: int
    app_version: str | None
    max_attempts: int
    #: None: no timeout for a job whose enqueue and class name none.
    default_timeout_seconds: float | None
    poll_interval_seconds: float
    heartbeat_interval_seconds: float
    job_threads: int
    reload_jobs: bool
    #: The packages job classes may be imported from (WorkerSettings.jobs).
    job_packages: tuple[str, ...]
    #: The size of the one pool the workers of one process share
    #: (:func:`fleet_pool_size`): the whole thread fleet's, or one worker
    #: process's own.
    pool_max_size: int
    #: The application whose providers the workers inject (``--app``,
    #: ``module:variable``); None: none. Built in each worker process
    #: (:class:`AppResources`), never handed over: a resource is per process.
    app: str | None = None

    @classmethod
    def from_settings(
        cls,
        settings: WorkerSettings,
        *,
        database_url: str,
        priority_ceiling: int,
        app_version: str | None,
        total_workers: int,
    ) -> WorkerPlan:
        """The plan a :class:`WorkerSettings` declares, the ceiling and the
        version already resolved (they have other sources too: the
        deployment's file, the environment). One construction for the
        command and an embedding application alike. The host capability is
        added here, as every worker advertises it. ``total_workers`` is how
        many workers share a process, and so its pool: the fleet's for
        threads, 1 for a worker process."""
        return cls(
            database_url=database_url,
            capabilities=(*settings.capabilities, f"host:{platform.node()}"),
            priority_ceiling=priority_ceiling,
            app_version=app_version,
            max_attempts=settings.max_attempts,
            default_timeout_seconds=settings.default_timeout_seconds,
            poll_interval_seconds=settings.poll_interval_seconds,
            heartbeat_interval_seconds=settings.heartbeat_interval_seconds,
            job_threads=settings.job_threads,
            reload_jobs=settings.reload,
            job_packages=settings.jobs,
            pool_max_size=fleet_pool_size(total_workers),
            app=settings.app,
        )

    @property
    def resolves_any_import(self) -> bool:
        """Whether these workers import any importable job class path a row
        names (``jobs = ["*"]``, :class:`~hyperdjango.jobs.pj.JobClassResolver`)."""
        return ANY_IMPORTABLE_JOB in self.job_packages

    def system(
        self,
        queue: str,
        index: int,
        resolver: JobClassResolver,
        db_offloader: BlockingOffloader,
        idle_jobs: IdleJobs | None = None,
        resources: JobResources | None = None,
    ) -> Worker:
        """The worker ``index`` of the fleet, on ``queue``, injecting
        ``resources`` (the fleet's, shared by every worker)."""
        return Worker(
            database_url=self.database_url,
            qname=queue,
            capabilities=self.capabilities,
            fleet_index=index,
            poll_interval_seconds=self.poll_interval_seconds,
            priority_ceiling=self.priority_ceiling,
            app_version=self.app_version,
            max_attempts=self.max_attempts,
            default_timeout_seconds=self.default_timeout_seconds,
            reload_jobs=self.reload_jobs,
            job_threads=self.job_threads,
            heartbeat_interval_seconds=self.heartbeat_interval_seconds,
            resolver=resolver,
            db_offloader=db_offloader,
            pool_max_size=self.pool_max_size,
            idle_jobs=idle_jobs,
            resources=resources,
        )


@dataclass(slots=True)
class FleetMember:
    """One worker of the fleet: its Worker, its thread, how it ended."""

    queue: str
    index: int
    system: Worker
    #: The worker's own DB threads, closed when its loop has ended.
    db_offloader: BlockingOffloader
    thread: threading.Thread = field(init=False)
    #: The exception the worker's loop ended with; None while it runs and
    #: when it stopped cleanly.
    failure: Exception | None = None


@dataclass(frozen=True, slots=True)
class FleetOutcome:
    """How a fleet ended, for the exit code and the operator."""

    planned: int
    started: int
    #: The workers whose loops ended on an exception.
    failed: tuple[FleetMember, ...]
    #: Job threads still running when every worker had stopped: synchronous
    #: jobs that timed out, which nothing can interrupt (see
    #: Worker.live_job_threads). The process exits without joining them.
    abandoned_job_threads: int

    @property
    def exit_code(self) -> int:
        """1 when any worker crashed; a stop that was asked for is a 0."""
        return 1 if self.failed else 0


@dataclass(slots=True)
class Fleet:
    """Every worker ``hyper jobs worker`` was asked for, as threads of this
    process: ``workers_per_queue`` on EACH of ``queues``."""

    plan: WorkerPlan
    queues: tuple[str, ...]
    workers_per_queue: int
    members: list[FleetMember] = field(default_factory=list)
    #: The fleet-wide index of this fleet's first worker: 0 for the command's
    #: thread fleet; a worker process of a process fleet is a fleet of one
    #: whose worker keeps the index the supervising fleet gave it.
    first_index: int = 0
    resolver: JobClassResolver = field(init=False)
    _stopping: threading.Event = field(default_factory=threading.Event)
    _started: bool = False
    #: Housekeeping every worker of this fleet runs when idle (one registry,
    #: so a job runs at most once per interval in the process).
    idle_jobs: IdleJobs = field(default_factory=IdleJobs)
    #: The resources its workers inject (``hyperdjango.jobs.resources``): an
    #: embedding queue's providers; None for the command's fleet, which then
    #: builds the ``--app`` application's (:class:`AppResources`) when it runs.
    resources: JobResources | None = None

    def __post_init__(self) -> None:
        self.resolver = JobClassResolver(
            reload_jobs=self.plan.reload_jobs, packages=self.plan.job_packages
        )

    @property
    def planned(self) -> int:
        return self.workers_per_queue * len(self.queues)

    @property
    def stopping(self) -> bool:
        return self._stopping.is_set()

    def request_stop(self) -> None:
        """Stop every worker started so far and start no more. Any thread."""
        self._stopping.set()
        for member in list(self.members):
            member.system.request_stop()

    def _on_signal(self, signum: int, frame: FrameType | None) -> None:
        if self._stopping.is_set():
            running = sum(1 for m in self.members if m.thread.is_alive())
            logger.info(
                "Signal {} received while stopping; waiting for {} worker(s) to "
                "finish the job each is running",
                signal.Signals(signum).name,
                running,
            )
            return
        logger.info(
            "Signal {} received: stopping {} worker(s) after their current job",
            signal.Signals(signum).name,
            len(self.members),
        )
        self.request_stop()

    def _member(self, queue: str, index: int) -> FleetMember:
        offloader = BlockingOffloader(
            threads=DB_THREADS_PER_WORKER, name=f"jobs-worker-{index}-db"
        )
        member = FleetMember(
            queue=queue,
            index=index,
            system=self.plan.system(
                queue, index, self.resolver, offloader, self.idle_jobs, self.resources
            ),
            db_offloader=offloader,
        )
        member.thread = platform_thread(
            _worker_body(member), name=f"jobs-worker-{index}", daemon=False
        )
        return member

    def start(self) -> None:
        """Start every worker as a thread of this process and return: any
        thread may call it, and nothing here touches signals -- the command
        (:meth:`run`) and an embedding application (``hyperdjango.jobs.embed``) each
        decide what stops the fleet. Starting twice is refused."""
        if self._started:
            raise RuntimeError("this fleet was already started")
        # The declared job packages, imported here, on the starting thread:
        # a package that does not import is refused before any worker
        # exists, and every named job (@job(name=...)) has registered before
        # the first claim.
        self.resolver.import_declared()
        # The attempt-log capture handler, installed now, on the starting
        # thread (an embedding application's startup, the command's main
        # thread): installed at a worker's first attempt instead, it was a
        # logger.add() -- a module global rebound -- at whatever moment a
        # serving process first ran a job.
        install_capture()
        self._started = True
        # Worker ids are unique across the whole fleet, not per queue:
        # they name each worker's threads and its log lines.
        fleet = [q for q in self.queues for _ in range(self.workers_per_queue)]
        for index, queue in enumerate(fleet, start=self.first_index):
            if self._stopping.is_set():
                logger.warning(
                    "Stop requested during launch; {} of {} worker(s) "
                    "started, starting no more",
                    len(self.members),
                    len(fleet),
                )
                break
            member = self._member(queue, index)
            self.members.append(member)
            member.thread.start()
            logger.info("[worker {}] Started on queue {}", member.index, member.queue)
            # stagger the first polls instead of bunching them at the
            # same instant
            time.sleep(0.001 + jitter(0.009))
        if self._stopping.is_set():
            # A stop that landed between a member's construction and its
            # append reached no request_stop(); ask every member again
            # (asking a stopping worker twice is a no-op).
            self.request_stop()

    def is_running(self) -> bool:
        """True while the fleet is started, not stopping, and every worker
        it was asked for is alive -- for a readiness check, so a fleet whose
        workers died (and so claims nothing) is visible instead of a
        healthy-looking process that runs no jobs."""
        return (
            self._started
            and not self._stopping.is_set()
            and len(self.members) == self.planned
            and all(m.thread.is_alive() for m in self.members)
        )

    def wait(self, timeout: float | None = None) -> FleetOutcome:
        """Wait for every worker to end (each bounded by ``timeout`` when
        given) and say how it went."""
        for member in self.members:
            member.thread.join(timeout)
        failed = tuple(m for m in self.members if m.failure is not None)
        if failed:
            logger.error(
                "{} of {} worker(s) failed: {}",
                len(failed),
                len(self.members),
                "; ".join(
                    f"worker {m.index} on queue {m.queue}: {m.failure!r}"
                    for m in failed
                ),
            )
        return FleetOutcome(
            planned=self.planned,
            started=len(self.members),
            failed=failed,
            abandoned_job_threads=sum(
                m.system.live_job_threads() for m in self.members
            ),
        )

    def run(self) -> FleetOutcome:
        """Start the fleet, wait for every worker to end, say how it went.

        Must run on the main thread: it installs the process's stop signals
        (and restores the previous handlers when it returns).
        """
        if threading.current_thread() is not threading.main_thread():
            raise RuntimeError(
                "Fleet.run() installs the process's SIGTERM/SIGINT handlers and "
                "must be called on the main thread"
            )
        # The application's providers (--app), built before any worker can
        # claim and closed after the last one stopped. An embedding queue
        # hands its own resources in instead.
        app_resources = (
            AppResources.open(self.plan.app, self.queues)
            if self.resources is None and self.plan.app is not None
            else None
        )
        if app_resources is not None:
            self.resources = app_resources.resources
        previous = {s: signal.signal(s, self._on_signal) for s in STOP_SIGNALS}
        try:
            self.start()
            return self.wait()
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)
            if app_resources is not None:
                app_resources.close()


@dataclass(slots=True)
class AppResources:
    """The resources a standalone worker process injects: the providers the
    application (``--app``) declares for the queues it serves -- each
    installed :class:`~hyperdjango.jobs.queue.JobQueue`'s, then
    ``app.provide`` -- built once on a loop of their own that stays open
    while the workers run (an async client keeps the loop it was built on),
    and closed on it when they stopped."""

    resources: JobResources
    loop: asyncio.AbstractEventLoop

    @classmethod
    def open(cls, app_path: str, queues: tuple[str, ...]) -> AppResources:
        """Load ``app_path``, combine the providers its installed queues
        among ``queues`` declare (``JobResources.combined``: one type
        provided two ways is refused by name), and start them."""
        app = load_app(app_path)
        declared = declared_resources(app).by_queue
        resources = JobResources.combined(
            {name: declared[name] for name in queues if name in declared},
            app.get_service,
        )
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(resources.start())
        except BaseException:  # blind-except: a factory that failed leaves no open loop behind; the failure propagates
            loop.close()
            raise
        logger.info(
            "Job resources from {}: {}",
            app_path,
            ", ".join(kind.__qualname__ for kind in resources.provided()) or "none",
        )
        return cls(resources, loop)

    def close(self) -> None:
        """Close what the factories opened, then the loop."""
        try:
            self.loop.run_until_complete(self.resources.stop())
        finally:
            self.loop.close()


def _worker_body(member: FleetMember) -> Callable[[], None]:
    """The thread target for one worker: its loop, run to the end."""

    async def main() -> None:
        # The loop lives as long as the thread and runs job code: its
        # default executor isolates each item's context like the platform's
        # other long-lived loops (hyperdjango.threadstart).
        isolate_default_executor(
            asyncio.get_running_loop(), f"jobs-worker-{member.index}-default"
        )
        await member.system.run()

    def body() -> None:
        try:
            asyncio.run(main())
        except Exception as e:  # blind-except: recorded on the member for the exit code and logged with the worker it belongs to
            # Recorded for the exit code -- a fleet whose workers died on the
            # first statement must not exit 0 -- and logged with the worker it
            # belongs to.
            member.failure = e
            FLEET_WORKER_DEATHS.inc_tuple(FLEET_DIED_THREAD)
            logger.exception(f"[worker {member.index} on queue {member.queue}] crashed")
        finally:
            # the loop has ended, and with it every statement it offloaded
            member.db_offloader.close()

    return body


# ============================================================================
# The process fleet: ``[worker] isolation = "processes"``
# ============================================================================

#: The module a worker process runs (``python -m``): a thread fleet of one.
MEMBER_MODULE: Final = "hyperdjango.jobs.fleet_member"

#: The first restart of a worker process that died waits this long; each
#: further death in a row doubles it, up to :data:`RESTART_BACKOFF_MAX`. A
#: worker that dies at startup (an import its job modules fail, a database
#: refusing connections) is restarted at a pace that cannot spin the host.
RESTART_BACKOFF_FIRST: Final = 1.0
RESTART_BACKOFF_MAX: Final = 60.0

#: A worker process that served at least this long before it died is not
#: crash-looping: its restart waits the first delay again.
RESTART_STABLE_SECONDS: Final = 60.0

#: The longest the supervisor sleeps between looks at its workers when
#: nothing wakes it. A worker's death and a stop request wake it at once
#: (the worker's channel reaches end-of-file, the stop writes to the wake
#: socket); this is the backstop for a worker whose job code closed the
#: channel itself.
SUPERVISE_TICK_SECONDS: Final = 5.0

#: How long the supervisor waits to reap a worker whose channel has closed:
#: the channel closes as the process exits, so the reap follows at once.
REAP_SECONDS: Final = 5.0

#: Bounds on handing a worker process its :class:`MemberSpec`: the frame is a
#: few kilobytes (the plan and ``sys.path``), and both ends give up rather
#: than wait on a peer that never reads or never writes.
SPEC_MAX_BYTES: Final = 1024 * 1024
SPEC_TRANSFER_SECONDS: Final = 60.0
_SPEC_HEADER: Final = struct.Struct(">I")


def restart_delay(deaths_in_a_row: int) -> float:
    """Seconds before restarting a worker process that has died
    ``deaths_in_a_row`` times without serving :data:`RESTART_STABLE_SECONDS`
    between deaths: 1, 2, 4, ... capped at :data:`RESTART_BACKOFF_MAX`."""
    return exponential(
        max(deaths_in_a_row, 1), first=RESTART_BACKOFF_FIRST, cap=RESTART_BACKOFF_MAX
    )


class MemberSpecError(ValueError):
    """A worker process was handed a spec it cannot run: a frame that is not
    one, or a value that is not what the plan declares."""


def _wire_str(doc: JSONObject, key: str) -> str:
    value = doc.get(key)
    if not isinstance(value, str):
        raise MemberSpecError(f"spec field {key!r} is not a string: {value!r}")
    return value


def _wire_int(doc: JSONObject, key: str) -> int:
    value = doc.get(key)
    if not isinstance(value, int) or isinstance(value, bool):
        raise MemberSpecError(f"spec field {key!r} is not an integer: {value!r}")
    return value


def _wire_float(doc: JSONObject, key: str) -> float:
    value = doc.get(key)
    if not isinstance(value, float):
        raise MemberSpecError(f"spec field {key!r} is not a float: {value!r}")
    return value


def _wire_bool(doc: JSONObject, key: str) -> bool:
    value = doc.get(key)
    if not isinstance(value, bool):
        raise MemberSpecError(f"spec field {key!r} is not a boolean: {value!r}")
    return value


def _wire_strs(doc: JSONObject, key: str) -> tuple[str, ...]:
    value = doc.get(key)
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise MemberSpecError(f"spec field {key!r} is not a list of strings: {value!r}")
    return tuple(value)


def _wire_optional_str(doc: JSONObject, key: str) -> str | None:
    value = doc.get(key)
    if value is not None and not isinstance(value, str):
        raise MemberSpecError(f"spec field {key!r} is not a string or null: {value!r}")
    return value


def _wire_optional_seconds(doc: JSONObject, key: str) -> float | None:
    """A number of seconds or null, as the plan holds it: an int and a float
    each read back as themselves (the JSON frame keeps the two apart)."""
    value = doc.get(key)
    if value is not None and (
        not isinstance(value, int | float) or isinstance(value, bool)
    ):
        raise MemberSpecError(
            f"spec field {key!r} is not a number of seconds or null: {value!r}"
        )
    return value


def _wire_table(doc: JSONObject, key: str) -> JSONObject:
    value = doc.get(key)
    if not isinstance(value, dict):
        raise MemberSpecError(f"spec field {key!r} is not an object: {value!r}")
    return value


@dataclass(frozen=True, slots=True)
class MemberSpec:
    """Everything one worker process is started with: the fleet's one plan,
    its queue and fleet-wide index, and the supervisor's ``sys.path`` (the
    ``--sys-path`` entries and whatever made the job modules importable there).

    Handed over on the worker's channel, never on its command line: the plan
    carries the database URL, password and all, and an argument is readable
    by every account on the host. Round-trips exactly (:meth:`encode`,
    :meth:`decode`), every value checked against the type the plan declares.
    """

    plan: WorkerPlan
    queue: str
    index: int
    sys_path: tuple[str, ...]

    def encode(self) -> bytes:
        """The spec as one length-prefixed frame."""
        payload = fast_json_dumps(
            {
                "plan": dataclasses.asdict(self.plan),
                "queue": self.queue,
                "index": self.index,
                "sys_path": list(self.sys_path),
            }
        )
        if len(payload) > SPEC_MAX_BYTES:
            raise MemberSpecError(
                f"a worker spec of {len(payload)} bytes is over the "
                f"{SPEC_MAX_BYTES}-byte frame bound (sys.path that long?)"
            )
        return _SPEC_HEADER.pack(len(payload)) + payload

    @classmethod
    def decode(cls, payload: bytes) -> MemberSpec:
        """The spec in ``payload`` (one frame's body), or MemberSpecError."""
        try:
            doc = fast_json_loads(payload.decode())
        except (ValueError, UnicodeDecodeError) as e:
            raise MemberSpecError(f"a worker spec that is not JSON: {e}") from e
        if not isinstance(doc, dict):
            raise MemberSpecError(f"a worker spec that is not an object: {doc!r}")
        plan = _wire_table(doc, "plan")
        return cls(
            plan=WorkerPlan(
                database_url=_wire_str(plan, "database_url"),
                capabilities=_wire_strs(plan, "capabilities"),
                priority_ceiling=_wire_int(plan, "priority_ceiling"),
                app_version=_wire_optional_str(plan, "app_version"),
                max_attempts=_wire_int(plan, "max_attempts"),
                default_timeout_seconds=_wire_optional_seconds(
                    plan, "default_timeout_seconds"
                ),
                poll_interval_seconds=_wire_float(plan, "poll_interval_seconds"),
                heartbeat_interval_seconds=_wire_float(
                    plan, "heartbeat_interval_seconds"
                ),
                job_threads=_wire_int(plan, "job_threads"),
                reload_jobs=_wire_bool(plan, "reload_jobs"),
                job_packages=_wire_strs(plan, "job_packages"),
                pool_max_size=_wire_int(plan, "pool_max_size"),
                app=_wire_optional_str(plan, "app"),
            ),
            queue=_wire_str(doc, "queue"),
            index=_wire_int(doc, "index"),
            sys_path=_wire_strs(doc, "sys_path"),
        )

    def fleet(self) -> Fleet:
        """The thread fleet of one this worker process runs."""
        return Fleet(
            plan=self.plan,
            queues=(self.queue,),
            workers_per_queue=1,
            first_index=self.index,
        )


def receive_member_spec(channel: socket.socket) -> MemberSpec:
    """Read the one spec frame the supervisor sends a new worker process,
    within :data:`SPEC_TRANSFER_SECONDS`; MemberSpecError when the frame is
    short, oversized or not a spec. Leaves the channel blocking."""
    channel.settimeout(SPEC_TRANSFER_SECONDS)
    try:
        header = _receive_exactly(channel, _SPEC_HEADER.size)
        (length,) = _SPEC_HEADER.unpack(header)
        if length > SPEC_MAX_BYTES:
            raise MemberSpecError(
                f"a worker spec frame of {length} bytes is over the "
                f"{SPEC_MAX_BYTES}-byte bound"
            )
        return MemberSpec.decode(_receive_exactly(channel, length))
    finally:
        channel.settimeout(None)


def _receive_exactly(channel: socket.socket, count: int) -> bytes:
    chunks: list[bytes] = []
    remaining = count
    while remaining:
        chunk = channel.recv(min(remaining, 65536))
        if not chunk:
            raise MemberSpecError(
                f"the worker spec ended {remaining} byte(s) short: the "
                "supervisor closed the channel"
            )
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


@dataclass(frozen=True, slots=True)
class ProcessExit:
    """How one worker process ended."""

    index: int
    queue: str
    pid: int
    #: :attr:`subprocess.Popen.returncode`: the exit status, or minus the
    #: signal that killed it.
    returncode: int

    @property
    def clean(self) -> bool:
        """An exit 0, or a death by a stop signal: a worker killed by SIGTERM
        before it installed its handler is the ordinary shape of a stop that
        reaches a worker still starting up, not a fault."""
        return self.returncode == 0 or -self.returncode in GRACEFUL_STOP_SIGNALS

    @property
    def describe(self) -> str:
        """``exit 13`` or ``signal SIGKILL``, for a log line."""
        if self.returncode < 0:
            try:
                return f"signal {signal.Signals(-self.returncode).name}"
            except ValueError:
                return f"signal {-self.returncode}"
        return f"exit {self.returncode}"


#: Signals whose death counts as a stop (:attr:`ProcessExit.clean`).
GRACEFUL_STOP_SIGNALS: Final = frozenset(STOP_SIGNALS)


@dataclass(slots=True)
class ProcessMember:
    """One worker of a process fleet: the process holding it now (None while
    it waits to be restarted), the channel to it, and its restart history."""

    queue: str
    index: int
    process: subprocess.Popen[bytes] | None = None
    #: The supervisor's end of the worker's channel: end-of-file here is the
    #: worker's exit, and the worker's end reaches end-of-file if this
    #: process dies, so a worker never outlives its supervisor.
    channel: socket.socket | None = None
    #: time.monotonic() of the current process's start.
    started_monotonic: float = 0.0
    starts: int = 0
    #: Deaths without :data:`RESTART_STABLE_SECONDS` of serving between them.
    deaths_in_a_row: int = 0
    #: time.monotonic() of the next start while the member waits for one.
    restart_due: float | None = None
    #: How the last process ended.
    last_exit: ProcessExit | None = None

    def alive(self) -> bool:
        """True while a process holds this worker and has not exited. Safe
        from any thread (Popen.poll takes its own lock)."""
        process = self.process
        return process is not None and process.poll() is None


@dataclass(frozen=True, slots=True)
class ProcessFleetOutcome:
    """How a process fleet ended, for the exit code and the operator."""

    planned: int
    started: int
    #: Worker processes that died while the fleet was serving (each was
    #: restarted, or was waiting to be when the stop came).
    deaths: tuple[ProcessExit, ...]
    #: Workers whose LAST process ended in a failure: a worker that crashed
    #: at the stop, or that was dead and waiting for its restart when it came.
    failed: tuple[ProcessExit, ...]

    @property
    def exit_code(self) -> int:
        """1 when a worker ended in a failure; a stop that was asked for, with
        every worker stopping cleanly, is a 0 -- whatever was restarted
        before it (each death is in the log and in :attr:`deaths`)."""
        return 1 if self.failed else 0


@dataclass(frozen=True, slots=True)
class _SupervisorIO:
    """What a running supervisor waits on: one selector over every worker's
    channel and a wake socket a stop request writes to, so a stop from any
    thread (or the signal handler) ends the wait at once. Opened by
    :meth:`ProcessFleet.run` and closed when it returns, so a fleet that is
    never run holds no descriptor."""

    selector: selectors.BaseSelector
    wake_read: socket.socket
    wake_write: socket.socket

    @classmethod
    def open(cls) -> _SupervisorIO:
        wake_read, wake_write = socket.socketpair()
        wake_read.setblocking(False)
        wake_write.setblocking(False)
        selector = selectors.DefaultSelector()
        selector.register(wake_read, selectors.EVENT_READ, None)
        return cls(selector=selector, wake_read=wake_read, wake_write=wake_write)

    def wake(self) -> None:
        # A full or closed wake socket already holds (or no longer needs) a
        # wakeup.
        with contextlib.suppress(OSError):
            self.wake_write.send(b"\0")

    def drain(self) -> None:
        with contextlib.suppress(OSError):
            while self.wake_read.recv(4096):
                pass

    def close(self) -> None:
        self.selector.close()
        self.wake_read.close()
        self.wake_write.close()


@dataclass(slots=True)
class ProcessFleet:
    """Every worker ``hyper jobs worker --isolation processes`` was asked
    for, each an OS process of its own: ``workers_per_queue`` on EACH of
    ``queues``, supervised by the process calling :meth:`run`.

    A worker process runs exactly what a thread fleet's worker runs (a
    :class:`Fleet` of one, ``hyperdjango.jobs.fleet_member``), on its own pool
    (``plan.pool_max_size``: :func:`fleet_pool_size` of 1). One that dies
    while the fleet serves -- a job's ``os._exit``, a segfault, an OOM kill,
    anything -- is logged with how it ended and started again after
    :func:`restart_delay`; the job it was running is the monitor's to
    recover, as any lost worker's is (its heartbeat stops). A stop forwards
    SIGTERM to every worker process and returns once each has ended.
    """

    plan: WorkerPlan
    queues: tuple[str, ...]
    workers_per_queue: int
    members: list[ProcessMember] = field(default_factory=list)
    #: Every worker process death while serving, in order.
    deaths: list[ProcessExit] = field(default_factory=list)
    _stopping: threading.Event = field(default_factory=threading.Event)
    _started: bool = False
    #: The supervisor's selector and wake socket while :meth:`run` runs.
    _io: _SupervisorIO | None = None

    @property
    def planned(self) -> int:
        return self.workers_per_queue * len(self.queues)

    @property
    def stopping(self) -> bool:
        return self._stopping.is_set()

    @property
    def restarts(self) -> int:
        """Worker processes started again after a death."""
        return sum(max(m.starts - 1, 0) for m in self.members)

    def request_stop(self) -> None:
        """Stop every worker process (SIGTERM: each finishes the job it is
        running) and start no more. Any thread."""
        self._stopping.set()
        for member in list(self.members):
            process = member.process
            if process is not None:
                # Popen.send_signal signals only a child not yet reaped: a
                # reaped pid may already name another process.
                with contextlib.suppress(ProcessLookupError):
                    process.send_signal(signal.SIGTERM)
        io = self._io
        if io is not None:  # not running yet: the flag is all a start reads
            io.wake()

    def _on_signal(self, signum: int, frame: FrameType | None) -> None:
        if self._stopping.is_set():
            logger.info(
                "Signal {} received while stopping; waiting for {} worker "
                "process(es) to finish the job each is running",
                signal.Signals(signum).name,
                sum(1 for m in self.members if m.process is not None),
            )
            return
        logger.info(
            "Signal {} received: stopping {} worker process(es) after their "
            "current job",
            signal.Signals(signum).name,
            len(self.members),
        )
        self.request_stop()

    def is_running(self) -> bool:
        """True while the fleet is started, not stopping, and every worker
        it was asked for is held by a live process -- the readiness a thread
        fleet reports: a worker that died and waits for its restart is
        capacity the fleet does not have."""
        return (
            self._started
            and not self._stopping.is_set()
            and len(self.members) == self.planned
            and all(m.alive() for m in self.members)
        )

    def run(self) -> ProcessFleetOutcome:
        """Start every worker process, supervise them until a stop, and say
        how it went. Must run on the main thread: it installs the process's
        stop signals (and restores the previous handlers when it returns)."""
        if threading.current_thread() is not threading.main_thread():
            raise RuntimeError(
                "ProcessFleet.run() installs the process's SIGTERM/SIGINT "
                "handlers and must be called on the main thread"
            )
        if self._started:
            raise RuntimeError("this fleet was already started")
        self._started = True
        io = self._io = _SupervisorIO.open()
        previous = {s: signal.signal(s, self._on_signal) for s in STOP_SIGNALS}
        try:
            self._start_all(io)
            self._supervise(io)
            return self._outcome()
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)
            # Closing a live worker's channel tells it its supervisor is
            # gone (it stops after its current job): reached only when the
            # supervision itself failed.
            for member in self.members:
                self._close_channel(member, io)
            self._io = None
            io.close()

    def _start_all(self, io: _SupervisorIO) -> None:
        # Worker ids are fleet-wide, as in a thread fleet: they name each
        # worker's threads, its log lines, and here its process.
        fleet = [q for q in self.queues for _ in range(self.workers_per_queue)]
        for index, queue in enumerate(fleet):
            if self._stopping.is_set():
                logger.warning(
                    "Stop requested during launch; {} of {} worker process(es) "
                    "started, starting no more",
                    len(self.members),
                    len(fleet),
                )
                return
            member = ProcessMember(queue=queue, index=index)
            self.members.append(member)
            self._spawn(member, io)
            # stagger the first polls instead of bunching them
            time.sleep(0.001 + jitter(0.009))

    def _spawn(self, member: ProcessMember, io: _SupervisorIO) -> None:
        """Start a process for ``member`` and hand it its spec. A start that
        fails is a death like any other: logged, and retried with backoff."""
        spec = MemberSpec(
            plan=self.plan,
            queue=member.queue,
            index=member.index,
            sys_path=tuple(sys.path),
        )
        frame = spec.encode()
        ours, theirs = socket.socketpair()
        argv = [
            sys.executable,
            # the interpreter options this process was started with (-X,
            # -W, ...): the private helper multiprocessing's spawn uses for
            # exactly this
            *subprocess._args_from_interpreter_flags(),
            "-m",
            MEMBER_MODULE,
            "--channel-fd",
            str(theirs.fileno()),
        ]
        member.restart_due = None
        member.starts += 1
        if member.starts > 1:
            FLEET_WORKER_RESTARTS.inc()
        try:
            process = subprocess.Popen(
                argv, stdin=subprocess.DEVNULL, pass_fds=(theirs.fileno(),)
            )
        except OSError as e:
            ours.close()
            theirs.close()
            FLEET_WORKER_DEATHS.inc_tuple(FLEET_DIED_PROCESS)
            logger.error(
                "[worker {} on queue {}] could not start a worker process: {!r}",
                member.index,
                member.queue,
                e,
            )
            member.started_monotonic = time.monotonic()
            self._schedule_restart(member, member.started_monotonic)
            return
        theirs.close()
        member.process = process
        member.started_monotonic = time.monotonic()
        try:
            ours.settimeout(SPEC_TRANSFER_SECONDS)
            ours.sendall(frame)
        except OSError as e:
            # The process ended (or never read) before it took its spec; its
            # exit is reaped below like any other.
            logger.error(
                "[worker {} on queue {}] process {} did not take its spec: {!r}",
                member.index,
                member.queue,
                process.pid,
                e,
            )
        ours.setblocking(False)
        member.channel = ours
        io.selector.register(ours, selectors.EVENT_READ, member)
        logger.info(
            "[worker {} on queue {}] {} as process {}",
            member.index,
            member.queue,
            "Started" if member.starts == 1 else "Restarted",
            process.pid,
        )
        if self._stopping.is_set():
            # A stop that landed while this process was being started reached
            # no request_stop() signal: send it now.
            with contextlib.suppress(ProcessLookupError):
                process.send_signal(signal.SIGTERM)

    def _supervise(self, io: _SupervisorIO) -> None:
        """Until a stop has been asked for AND every worker process has
        ended: reap the processes that end, restart the ones that died while
        serving once their delay is up."""
        while True:
            if self._stopping.is_set() and not any(
                m.process is not None for m in self.members
            ):
                return
            timeout = SUPERVISE_TICK_SECONDS
            if not self._stopping.is_set():
                dues = [
                    m.restart_due for m in self.members if m.restart_due is not None
                ]
                if dues:
                    timeout = min(max(min(dues) - time.monotonic(), 0.0), timeout)
            for key, _ in io.selector.select(timeout):
                if key.data is None:
                    io.drain()
                else:
                    self._channel_ready(key.data, io)
            now = time.monotonic()
            for member in self.members:
                process = member.process
                if process is not None:
                    code = process.poll()
                    if code is not None:
                        self._ended(member, process, code, now, io)
            if not self._stopping.is_set():
                for member in self.members:
                    due = member.restart_due
                    if due is not None and due <= now:
                        self._spawn(member, io)

    def _channel_ready(self, member: ProcessMember, io: _SupervisorIO) -> None:
        """The worker's channel is readable: it never writes after its spec,
        so this is end-of-file -- the process has exited, or is exiting."""
        channel = member.channel
        if channel is None:
            return
        try:
            if channel.recv(4096):
                return  # not end-of-file: nothing a worker sends is read
        except BlockingIOError:
            return
        except OSError:
            pass  # a reset is an end too
        self._close_channel(member, io)
        process = member.process
        if process is not None:
            # Its descriptors close as it exits: the reap follows at once.
            # A process that closed the channel itself and lives on is found
            # by the supervise tick's poll instead.
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=REAP_SECONDS)

    def _close_channel(self, member: ProcessMember, io: _SupervisorIO) -> None:
        channel = member.channel
        if channel is None:
            return
        member.channel = None
        with contextlib.suppress(KeyError, ValueError):
            io.selector.unregister(channel)
        channel.close()

    def _ended(
        self,
        member: ProcessMember,
        process: subprocess.Popen[bytes],
        returncode: int,
        now: float,
        io: _SupervisorIO,
    ) -> None:
        ended = ProcessExit(
            index=member.index,
            queue=member.queue,
            pid=process.pid,
            returncode=returncode,
        )
        self._close_channel(member, io)
        member.process = None
        member.last_exit = ended
        if self._stopping.is_set():
            if ended.clean:
                logger.info(
                    "[worker {} on queue {}] process {} stopped ({})",
                    member.index,
                    member.queue,
                    ended.pid,
                    ended.describe,
                )
            else:
                logger.error(
                    "[worker {} on queue {}] process {} ended with {} while stopping",
                    member.index,
                    member.queue,
                    ended.pid,
                    ended.describe,
                )
            return
        self.deaths.append(ended)
        FLEET_WORKER_DEATHS.inc_tuple(FLEET_DIED_PROCESS)
        served = now - member.started_monotonic
        delay = self._schedule_restart(member, now)
        logger.error(
            "[worker {} on queue {}] process {} died ({}) after {:.1f}s; the "
            "job it was running is recovered by the monitor once the worker's "
            "heartbeat is past the liveness grace; restarting it in {:.1f}s "
            "(death {} in a row)",
            member.index,
            member.queue,
            ended.pid,
            ended.describe,
            served,
            delay,
            member.deaths_in_a_row,
        )

    def _schedule_restart(self, member: ProcessMember, now: float) -> float:
        served = now - member.started_monotonic
        member.deaths_in_a_row = (
            1 if served >= RESTART_STABLE_SECONDS else member.deaths_in_a_row + 1
        )
        delay = restart_delay(member.deaths_in_a_row)
        member.restart_due = now + delay
        return delay

    def _outcome(self) -> ProcessFleetOutcome:
        failed = tuple(
            m.last_exit
            for m in self.members
            if m.last_exit is not None and not m.last_exit.clean
        )
        if failed:
            logger.error(
                "{} of {} worker process(es) ended in a failure: {}",
                len(failed),
                len(self.members),
                "; ".join(
                    f"worker {e.index} on queue {e.queue} (process {e.pid}): "
                    f"{e.describe}"
                    for e in failed
                ),
            )
        if self.deaths:
            logger.warning(
                "{} worker process death(s) while serving, {} restart(s)",
                len(self.deaths),
                self.restarts,
            )
        return ProcessFleetOutcome(
            planned=self.planned,
            started=len(self.members),
            deaths=tuple(self.deaths),
            failed=failed,
        )


#: Connection parameters whose value is a credential: printed masked.
_SECRET_DB_PARAMS: Final = frozenset({"password", "sslpassword"})


def render_worker_run(
    kwargs: Mapping[str, object], sources: Mapping[str, Mapping[str, str]]
) -> str:
    """``hyper jobs worker --print-config``: what this run would use -- the
    deployment's top-level keys, its ``[db_params]`` and the jobs database
    (password masked), then
    the ``[worker]`` table with every key's source after it and each unset
    key's effective value (the priority ceiling, the app version) with where
    it comes from.

    Raises CommandConfigError for a configuration the run would refuse."""
    options = kwargs["options"]
    settings = kwargs["settings"]
    if not isinstance(options, JobsOptions) or not isinstance(settings, WorkerSettings):
        raise TypeError(
            "hyper jobs worker's arguments are JobsOptions and WorkerSettings"
        )
    try:
        loaded = load_deployment_config(options.config_path, named=options.config_named)
        url = options.jobs_database_url(loaded)
    except ConfigError as exc:
        raise CommandConfigError(str(exc)) from exc
    if options.database:
        whence = "--database"
    elif get_setting("JOB_ENGINE_DATABASE_URL"):
        whence = "the JOB_ENGINE_DATABASE_URL setting (HYPER_JOB_ENGINE_DATABASE_URL)"
    else:
        whence = "the platform's database (DATABASE_URL)"
    top = deployment_sources(options.config_path)
    lines = [
        "# The configuration this `hyper jobs worker` run would use; each key's",
        "# source after it.",
        f"# jobs database: {redact_url_password(url) or '(none configured)'}  # {whence}",
    ]
    for key in sorted(KNOWN_TOP_LEVEL_KEYS - {"db_params"} - COMMAND_TABLES.keys()):
        # dynamic-attr: a JobsConfig field read by the name KNOWN_TOP_LEVEL_KEYS gives
        value = getattr(loaded, key)
        lines.append(f"{key} = {toml_value(value)}  # {top[key]}")
    lines.append("")
    if loaded.db_params:
        lines.append(f"[db_params]  # {top['db_params']}")
        for key, value in loaded.db_params.items():
            shown = MASKED if key in _SECRET_DB_PARAMS else value
            lines.append(f"{key} = {toml_value(shown)}")
        lines.append("")
    lines.append(
        render_toml(
            settings,
            table="worker",
            sources=sources["settings"],
            effective=settings.unset_effective(loaded),
        )
    )
    return "\n".join(lines)


@command(name=f"{GROUP} worker", print_config=render_worker_run)
def worker(
    options: JobsOptions,
    settings: Annotated[
        WorkerSettings,
        Configured(
            env_prefix="JOBS_WORKER",
            table="worker",
            default_file=DEFAULT_CONFIG_PATH,
        ),
    ],
) -> int:
    """Run a fleet of workers: --workers threads on EACH --queue, one process
    (or, with --isolation processes, one supervised process per worker).

    `--workers` is PER QUEUE: naming another queue never changes the
    capacity of the queues already named, and a worker is never started on
    a queue the operator did not name. Repeating a queue name asks for
    nothing extra. SIGTERM or SIGINT stops every worker after the job it is
    running; the exit code is 1 only when a worker crashed (with processes:
    when a worker's last process ended in a failure -- one that died while
    serving was restarted, and is in the log).

    Every setting is a field of :class:`WorkerSettings`: the ``[worker]``
    table of the deployment's jobs.toml (``-c``), a ``JOBS_WORKER_<FIELD>``
    variable, or the flag of the same name, flags over variables over the
    file -- the worker count included, which an application's embedded
    queue reads too. ``--print-config`` prints what this run would use --
    the deployment around it and the jobs database too, every key's source,
    and what each unset key resolves to."""
    queue, workers, sys_path = settings.queue, settings.workers, settings.sys_path
    priority_ceiling, app_version = settings.priority_ceiling, settings.app_version
    try:
        # A retired [web_listen] table, a [db_params] key the driver cannot
        # honour, an unknown key and a misplaced one are refused by the
        # loader itself (config.load_jobs_config); a file
        # named with -c must exist, the default path need not.
        loaded = load_deployment_config(options.config_path, named=options.config_named)
    except ConfigError as e:
        # A startup precondition, as a missing file named with -c (refused
        # while the command line is parsed) is: exit 2, never a fleet.
        logger.error("Failed to load the configuration: {}", e)
        return 2

    # ceiling precedence: explicit flag > JOBS_PRIORITY_CEILING > the file's
    # priority_ceiling > platform default — ONE config key, so a fleet does not
    # repeat the same number on four command lines (and forget one)
    if priority_ceiling is None:
        priority_ceiling = loaded.priority_ceiling
    try:
        check_priority_range(priority_ceiling, "--priority-ceiling")
    except ValueError as e:
        # A startup precondition, like the preflight's: refused before any
        # worker starts, where it used to crash every worker's first claim.
        logger.error("{}", e)
        return 2

    app_version = resolve_app_version(app_version, loaded.declared_app_version)

    if settings.app is not None:
        # A startup precondition like the others: an --app that does not
        # import, or names no application, is refused before any worker starts
        # (the fleet loads it again, from the import cache, to build its
        # resources).
        try:
            load_app(settings.app)
        except (ImportError, AttributeError, NotAHyperApp) as e:
            logger.error("--app {}: {}", settings.app, e)
            return 2

    url = options.jobs_database_url(loaded)
    if not url:
        logger.error("No database configured: {}", db.NO_JOBS_DATABASE_HINT)
        return 1

    # Ask the one question every worker is about to ask, before starting any
    # of them: exit code 2 (a startup precondition) rather than N workers
    # failing their first statement behind a fleet that reports it.
    problem = asyncio.run(schema.preflight_problem(url))
    if problem is not None:
        logger.error(problem)
        return 2

    # One full set of workers per DISTINCT named queue. Duplicates collapse
    # (asking for the same queue twice asks for the same set twice), which
    # also means `--queue Q --queue Q --workers 2` is two workers on Q
    # rather than four.
    queues = tuple(dict.fromkeys(queue))
    for pth in sys_path:
        # Also use requested directories as paths for job class lookups
        sys.path.append(pth)

    processes = settings.isolation == "processes"
    plan = WorkerPlan.from_settings(
        settings,
        database_url=url,
        priority_ceiling=priority_ceiling,
        app_version=app_version,
        # the workers sharing a pool: the whole thread fleet, or one per
        # worker process
        total_workers=1 if processes else workers * len(queues),
    )
    fleet: Fleet | ProcessFleet = (
        ProcessFleet(plan=plan, queues=queues, workers_per_queue=workers)
        if processes
        else Fleet(plan=plan, queues=queues, workers_per_queue=workers)
    )
    logger.info(
        "[{}] Starting {} worker(s) on each of {} queue(s) [{}] at priority "
        "ceiling {}{}: {} worker {} {}",
        __version__,
        workers,
        len(queues),
        ", ".join(queues),
        priority_ceiling,
        # Named at launch because it decides what the whole fleet will claim
        # and is otherwise visible only in the registry: an operator who typed
        # the wrong version, or whose config declared one they did not expect,
        # finds out here rather than from jobs that never run.
        f" advertising app version {app_version!r}" if app_version else "",
        fleet.planned,
        "process(es), each with a pool of its own, supervised by process"
        if processes
        else "thread(s) in process",
        os.getpid(),
    )
    if plan.resolves_any_import:
        # Said at launch, every launch: the opt-in hands whoever can write a
        # job row or a schedule the choice of what module these workers import.
        logger.warning(
            "jobs = ['{}']: these workers import ANY importable job class path a "
            "row names (a non-Job is still refused); declare the job packages "
            "instead to keep that choice the deployment's",
            ANY_IMPORTABLE_JOB,
        )
    if isinstance(fleet, ProcessFleet):
        # Each worker process leaves its own abandoned job threads behind
        # (fleet_member); the supervisor has none.
        return fleet.run().exit_code
    outcome = fleet.run()
    if outcome.abandoned_job_threads:
        # Timed-out synchronous jobs whose threads nothing can stop. The
        # interpreter's exit would join them -- forever, for a job that never
        # returns -- so the fleet leaves without them, after the log is out.
        logger.warning(
            "{} job thread(s) from timed-out synchronous jobs are still "
            "running; exiting without waiting for them",
            outcome.abandoned_job_threads,
        )
        logger.complete()
        os._exit(outcome.exit_code)
    return outcome.exit_code
