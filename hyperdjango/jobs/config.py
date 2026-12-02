"""The job engine's deployment configuration: one frozen :class:`JobsConfig`.

Loaded through the platform's site-config authority
(``hyperdjango.site_config.load_site_config``), so every value resolves the
way every service's does::

    JOBS_<FIELD> environment variable  >  jobs.toml  >  the default here

The file is ``jobs.toml`` -- the one every ``hyper jobs`` command (the
worker, the scheduler, the monitor, ``web``, ``ws``, ``bench`` and the operator
verbs) takes with the group's ``-c/--config``, and the service front
(``services/pyjobby/app.py``) reads beside itself -- parsed with
``tomllib``, never executed. A config format that runs code means every
daemon executes arbitrary Python from whatever path it was pointed at; inert
data cannot do that.

::

    # jobs.toml
    priority_ceiling = 1000
    app_version = "2026.07.28+a1b2c3d"
    liveness_grace_seconds = 60

and, overriding the file for one process or one deployment::

    JOBS_PRIORITY_CEILING=900  JOBS_APP_VERSION="$GIT_SHA"  hyper jobs -c jobs.toml worker ...

A value that varies per deployment (a build stamp) is an environment
variable: either the key's own ``JOBS_<KEY>``, or a ``${NAME}`` reference
in the file (``app_version = "${GIT_SHA}"``, or part of a value), replaced by
the platform's loader with ``NAME``'s value -- an unset variable refused by
name, never read as empty, and ``$${`` a literal ``${``
(:func:`hyperdjango.site_config.expand_env_references`, which every config
file the platform loads goes through).

THE DATABASE is one URL, resolved by ``hyperdjango.jobs.db.jobs_database_url``
for every component of the deployment alike -- the commands reading this
file, an application's embedded ``JobQueue`` that never reads it, the front,
the doctor: a command's ``--database`` (used as given), else the platform
setting ``JOB_ENGINE_DATABASE_URL`` (``HYPER_JOB_ENGINE_DATABASE_URL``, the Django
setting, ``.env``), else the platform's own (``DATABASE_URL`` /
``HYPER_DATABASE_URL`` / the settings tiers). This file does not name the
database: a second place to say it is a second answer, and an application's
queues, which never read the file, would not hear it. ``[db_params]`` holds
connection parameters -- libpq's keywords (``hyperdjango.connparams``) --
merged into that URL by the one platform helper, so TLS, a password or
service file and failover are a table away::

    [db_params]
    passfile = "/etc/jobs/pgpass"
    sslmode = "verify-full"
    sslrootcert = "/etc/jobs/ca.crt"
    target_session_attrs = "read-write"
    options = "-c application_name=jobs"

A key that is not a libpq connection parameter the native driver supports
(``statement_cache_size``; ``ssl``, which is refused naming ``sslmode``), or
one that contradicts the URL (another host or database), is refused by name
when the file loads.

``app_version``, ``liveness_grace_seconds`` and ``snapshot_interval_seconds`` (the
live feed's poll period: the bundled front and ``hyper jobs ws`` read it)
are declared here, once, because more than one process reads each. ``hyper jobs worker`` advertises the app version
(``hyper jobs worker --app-version`` overrides it) and an application stamps the same string
on what it enqueues (``JobClient(app_version=...)``). The liveness grace has
more than one reader: ``hyper jobs monitor`` sweeps by it (requeueing a silent
worker's in-flight jobs) while ``hyper jobs doctor``, ``/metrics``, the web
admin's workers page and the WebSocket dashboard REPORT by it -- so the
monitor has no flag or ``[monitor]`` key of its own for it (one used to let a
single run produce a fleet whose monitor considered a worker alive and whose
every UI called it dead). The daemons' own tables, ``[worker]``,
``[monitor]`` and ``[scheduler]`` (:data:`COMMAND_TABLES`), are each one
``command_config.Configured`` declaration: the file, ``JOBS_<TABLE>_<FIELD>``
and the flag.

WHAT THE PLATFORM LOADER DOES NOT REFUSE, :func:`load_jobs_config` does,
before handing the file over: a key :class:`JobsConfig` does not have (a
typo silently leaves the setting at its default in every process), a
top-level key written after a ``[table]`` header (TOML has no way back out to
the root, so it is a key of that table), a ``[db_params]`` key that is not a
connection parameter, a ``.py`` config, a file too large to be a
settings file, and a ``JOBS_*`` environment variable that names no key here
(:func:`check_environment`). One namespace per thing: ``JOBS_<KEY>`` is a key
of this file, and the engine's platform settings are ``JOB_ENGINE_*``
(``HYPER_JOB_ENGINE_DATABASE_URL``, read by every process, an application's
queues included) -- no name is in both. The type of each value is checked by the config classes
themselves (``__post_init__``), since the loader passes TOML values through
as parsed.
"""

import math
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Annotated, Final, Literal, get_args

from hyperdjango.command_config import Effective
from hyperdjango.commands import Option
from hyperdjango.connparams import ConnectParamValue, connect_parameters, connection_url
from hyperdjango.site_config import (
    SiteConfig,
    environment_variables,
    load_site_config,
)

from .db import (
    DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
    DEFAULT_LIVENESS_GRACE_SECONDS,
    DEFAULT_MONITOR_INTERVAL_SECONDS,
    DEFAULT_POLL_INTERVAL_SECONDS,
    DEFAULT_SCHEDULER_INTERVAL_SECONDS,
    DEFAULT_SNAPSHOT_INTERVAL_SECONDS,
    JOB_ENGINE_SETTING_PREFIX,
)
from .enqueue_rules import (
    DEFAULT_PRIORITY_CEILING,
    check_priority_range,
    check_timeout_seconds,
)
from .retry_strategies import DEFAULT_MAX_ATTEMPTS, check_max_attempts

#: Prefix of every environment variable that overrides the file:
#: ``JOBS_PRIORITY_CEILING``, ``JOBS_APP_VERSION``,
#: ``JOBS_LIVENESS_GRACE_SECONDS``, ``JOBS_WORKER_<FIELD>``. The engine's
#: PLATFORM settings are another namespace, never file keys:
#: ``JOB_ENGINE_*`` (:data:`~hyperdjango.jobs.db.JOB_ENGINE_SETTING_PREFIX`),
#: environment ``HYPER_JOB_ENGINE_<NAME>`` as every setting's is -- so no
#: setting and no variable here share a name or a prefix
#: (``tests/test_job_engine_namespaces_apart.py``).
ENV_PREFIX: Final = "JOBS"

#: Where every daemon looks when ``-c/--config`` is not given.
DEFAULT_CONFIG_PATH: Final = "./jobs.toml"

#: The doctor's backlog thresholds unless a run sets them (``hyper jobs
#: doctor --max-depth`` / ``--max-age-seconds``, or ``hyper doctor --opt
#: jobs.max_depth=N``). Here rather than in :mod:`hyperdjango.jobs.doctor` so a
#: command declaring them as defaults does not import the doctor to start.
DEFAULT_MAX_DEPTH: Final = 10000
DEFAULT_MAX_AGE_SECONDS: Final = 3600

#: A config file larger than this is refused unread. A settings file is
#: kilobytes; a megabytes-large one is a mistake or a resource-exhaustion
#: attempt, and reading it into memory to then reject it is the exhaustion.
_MAX_CONFIG_BYTES: Final = 1024 * 1024


class ConfigError(RuntimeError):
    """A config file cannot be loaded, or a value in it (or in a
    ``JOBS_*`` variable) is invalid.

    Subclasses RuntimeError so callers catching RuntimeError keep working.
    Library code raises; CLI entry points decide whether to exit."""


#: Top-level keys a jobs config once held and may no longer, each with
#: where the setting lives now. Refused by name: a retired key is a file that
#: still LOOKS like it says something.
RETIRED_KEYS: frozendict[str, str] = frozendict(
    {
        "web_listen": (
            "a job class that overrides Job.web() is served by the application "
            "serving its queue -- the service front, `hyper jobs web`, any "
            "app that JobQueue.install()s -- at "
            "/jobs/web/<job_name>, behind the class's web_permission; "
            "no worker listens on a socket of its own and there is no path "
            "allowlist to declare. Remove the [web_listen] table"
        ),
    }
)


class RetiredConfigKey(ConfigError):
    """A config file carries a key in :data:`RETIRED_KEYS`.

    Its own class so a command can report it as what it is -- a file that
    says something false -- rather than as a file it could not use.
    """

    def __init__(self, key: str, filename: str):
        super().__init__(
            f"{filename} sets {key}, which is retired: {RETIRED_KEYS[key]}."
        )
        self.key = key
        self.filename = filename


#: The ``[worker] jobs`` entry that opens job-class resolution to ANY
#: importable dotted path (the original engine's ``pydoc.locate``), instead of
#: the declared packages. Named alone: beside a package it would say two
#: things at once, and is refused.
ANY_IMPORTABLE_JOB: Final = "*"


def check_snapshot_interval(
    seconds: float, name: str = "snapshot_interval_seconds"
) -> None:
    """Refuse a live-feed snapshot interval that is not a finite number of
    seconds above 0 (ValueError naming ``name``): the feed sleeps it between
    polls, so 0 is a busy loop and infinity a feed that never polls."""
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError(
            f"{name} must be a finite number of seconds above 0, got {seconds!r}"
        )


#: How many heartbeats a liveness grace must span: a grace under two beats
#: declares a LIVE worker dead whenever one beat is late (a slow statement, a
#: GC pause, a loaded host), and the monitor then requeues -- or, once the lost
#: attempt spends the budget, dead-letters -- jobs that are still running.
MIN_HEARTBEATS_PER_GRACE: Final = 2


def check_heartbeat_interval(seconds: float) -> None:
    """Refuse a heartbeat interval that is not a finite number of seconds
    above 0 (ValueError): the worker sleeps it between beats."""
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError(
            f"heartbeat_interval_seconds must be a finite number of seconds "
            f"above 0, got {seconds!r}"
        )


def check_grace_covers_heartbeat(
    liveness_grace_seconds: float, heartbeat_interval_seconds: float, where: str
) -> None:
    """Refuse a liveness grace under :data:`MIN_HEARTBEATS_PER_GRACE`
    heartbeats where both numbers are known (ValueError naming ``where`` and
    both values). With a 90 s heartbeat and a 60 s grace every live worker
    reads dead between beats, and the monitor -- in process, for an embedded
    fleet -- takes its own workers' running jobs from them."""
    floor = MIN_HEARTBEATS_PER_GRACE * heartbeat_interval_seconds
    if liveness_grace_seconds < floor:
        raise ValueError(
            f"{where}: liveness_grace_seconds={liveness_grace_seconds:g} is under "
            f"{MIN_HEARTBEATS_PER_GRACE} x heartbeat_interval_seconds="
            f"{heartbeat_interval_seconds:g} ({floor:g}s): a worker one beat late "
            f"would read as dead and the monitor would requeue or dead-letter the "
            f"jobs it is still running. Raise the grace, or lower the heartbeat"
        )


def check_job_packages(packages: tuple[str, ...]) -> None:
    """Refuse a ``[worker] jobs`` list that says two things: the
    :data:`ANY_IMPORTABLE_JOB` wildcard beside named packages. ValueError
    naming both readings."""
    if ANY_IMPORTABLE_JOB in packages and len(set(packages)) > 1:
        named = ", ".join(p for p in packages if p != ANY_IMPORTABLE_JOB)
        raise ValueError(
            f"jobs = {list(packages)!r} names '{ANY_IMPORTABLE_JOB}' (any importable "
            f"job class) beside packages ({named}): one or the other -- "
            f"['{ANY_IMPORTABLE_JOB}'] alone resolves every path, the packages alone "
            "only theirs"
        )


def check_db_params(db_params: Mapping[str, ConnectParamValue]) -> None:
    """Refuse a ``[db_params]`` table the platform cannot turn into a URL
    (ValueError naming the key), before any process connects with it.

    TOML has no way back out to the root: a top-level setting written after
    the ``[db_params]`` header is a key OF that table, so a key that is one of
    this file's own settings is refused naming where it belongs. Every other
    key goes through :func:`hyperdjango.connparams.connect_parameters` (the
    supported libpq names and the refusals) and, as a URL, the
    native parser (``_dsn_parse``), so a value it refuses is refused here."""
    own = {f.name for f in fields(JobsConfig)}
    for key in db_params:
        if key in own:
            raise ValueError(
                f"[db_params] holds {key!r}, which is a TOP-LEVEL jobs setting "
                "written after the [db_params] header (TOML reads it as part of "
                "that table): move it above the first [table] header"
            )
    try:
        params = connect_parameters(db_params)
        if params:
            # A URL of the parameters alone, read by the native parser.
            connection_url(params=params)
    except ValueError as exc:
        raise ValueError(f"[db_params]: {exc}") from exc


#: Workers per queue when the deployment names no count (``[worker] workers``).
DEFAULT_WORKERS: Final[int] = 4


#: What holds a fleet's workers (``[worker] isolation``): ``threads`` of the
#: one fleet process (the default: one interpreter, one pool, one import of
#: the job modules -- docs/SCALE.md "Sizing" has the measured cost), or
#: ``processes``, one OS process per worker supervised by the fleet process,
#: so a job that kills its interpreter (a segfault, ``os._exit``, an OOM
#: kill) or leaks memory takes down only its own worker, and no module state
#: is shared between workers.
#: A plain alias, not a ``type`` statement: the loaders and the flag read the
#: ``Literal`` itself off the annotation.
WorkerIsolation = Literal["threads", "processes"]

#: The isolations, in the order the flag lists them.
WORKER_ISOLATIONS: Final[tuple[str, ...]] = get_args(WorkerIsolation)


@dataclass(frozen=True, slots=True)
class WorkerSettings:
    """What ``hyper jobs worker`` runs: the ``[worker]`` table of
    ``jobs.toml``, a ``JOBS_WORKER_<FIELD>`` variable, or a flag -- one
    declaration for all three (``hyperdjango.command_config``), flags over
    variables over the file over these defaults.
    ``hyper jobs worker --print-config`` prints what a run would use.
    """

    queue: Annotated[
        tuple[str, ...],
        Option(
            "Queue to process. Repeatable: EVERY named queue gets its own full "
            "set of --workers workers (2 queues x --workers 4 = 8 workers). "
            "Repeating the same name changes nothing. No worker is ever started "
            "on a queue you did not name."
        ),
    ] = ("default",)
    capabilities: Annotated[
        tuple[str, ...], Option("Capabilities these workers advertise (repeatable)")
    ] = ()
    workers: Annotated[
        int,
        Option(
            "Workers to start PER --queue, each a thread of this one process "
            "or, with --isolation processes, a process of its own (total = "
            "this x the number of distinct queues named). The deployment's "
            "one count: an application's JobQueue(workers=None) starts this "
            "many too",
            ge=1,
        ),
    ] = DEFAULT_WORKERS
    isolation: Annotated[
        WorkerIsolation,
        Option(
            "What holds the workers. 'threads': threads of this one process, "
            "sharing one interpreter, one database pool and one import of the "
            "job modules (the lighter fleet). 'processes': one OS process per "
            "worker, each with its own pool, supervised by this one -- a job "
            "that kills its interpreter (segfault, os._exit, OOM kill) or "
            "leaks memory takes down only its own worker, which is restarted "
            "with backoff while the monitor recovers its job, and no module "
            "state is shared between workers"
        ),
    ] = "threads"
    priority_ceiling: Annotated[
        int | None,
        Option(
            "Priority CEILING for these workers: they claim jobs whose priority is "
            "<= this and are blind to everything above it. LOWER priority is MORE "
            "urgent. Unset: the deployment's priority_ceiling"
        ),
    ] = None
    app_version: Annotated[
        str | None,
        Option(
            "APPLICATION code version these workers advertise: a job pinned "
            "to an app_version is claimed ONLY by a worker advertising the "
            "same one. Unset: the deployment's app_version"
        ),
    ] = None
    sys_path: Annotated[
        tuple[str, ...],
        Option("Extra sys.path entries the job modules are imported from (repeatable)"),
    ] = (".",)
    max_attempts: Annotated[
        int,
        Option(
            "Attempts before a job is dead-lettered (state 'dead_lettered') when "
            "neither its enqueue nor its job class names max_attempts"
        ),
    ] = DEFAULT_MAX_ATTEMPTS
    default_timeout_seconds: Annotated[
        float | None,
        Option(
            "Deadline in seconds (fractional) of a job whose enqueue and class "
            "name none (1 hour); none: no timeout. 0 is refused"
        ),
    ] = 3600.0
    poll_interval_seconds: Annotated[
        float,
        Option(
            "Seconds between job polls when idle (LISTEN/NOTIFY wakes workers sooner)"
        ),
    ] = DEFAULT_POLL_INTERVAL_SECONDS
    job_threads: Annotated[
        int,
        Option(
            "Size of each worker's job-thread pool, and so how many ABANDONED "
            "threads (from timed-out synchronous jobs, which cannot be stopped) "
            "it tolerates before it stops claiming and logs that it is doing so"
        ),
    ] = 8
    heartbeat_interval_seconds: Annotated[
        float,
        Option(
            "Seconds between worker registry heartbeats (jorb_worker.last_seen_at). "
            "The deployment's liveness_grace_seconds judges death against this cadence "
            "and must stay comfortably above it"
        ),
    ] = DEFAULT_HEARTBEAT_INTERVAL_SECONDS
    jobs: Annotated[
        tuple[str, ...],
        Option(
            "A package (or module) job classes may be imported from: a row's "
            "job_name outside every one named here, and not already loaded "
            "by the process, is refused (repeatable). '*' alone imports ANY "
            "importable dotted path a row names (still refusing a non-Job): "
            "the original engine's behaviour, an explicit opt-in"
        ),
    ] = ()
    app: Annotated[
        str | None,
        Option(
            "The application (module:variable) whose providers these workers "
            "inject into a task's resource parameters: the providers of the "
            "JobQueue it installs for each --queue (queue.provide), then its "
            "own (app.provide). Built once per worker process before the "
            "workers start, closed after they stop. Unset: no providers -- a "
            "job needing a resource is dead-lettered at claim, naming it"
        ),
    ] = None
    reload: Annotated[
        bool,
        Option(
            "Re-import a job's module when its source changes (development "
            "loop; off by default so production never re-executes module code "
            "on every job)"
        ),
    ] = False

    def __post_init__(self) -> None:
        check_job_packages(self.jobs)
        check_timeout_seconds(self.default_timeout_seconds, "default_timeout_seconds")
        # What a job whose enqueue and class name no max_attempts spends: the
        # same bounds an enqueue's budget is held to.
        check_max_attempts(self.max_attempts)
        check_heartbeat_interval(self.heartbeat_interval_seconds)
        if self.workers < 1:
            raise ValueError(f"workers must be at least 1, got {self.workers}")
        if self.isolation not in WORKER_ISOLATIONS:
            # The file, the variable and the flag each refuse this already;
            # a WorkerSettings built in Python is refused here.
            raise ValueError(
                f"WorkerSettings.isolation={self.isolation!r} is not one of "
                f"{', '.join(WORKER_ISOLATIONS)}"
            )

    def unset_effective(self, deployment: JobsConfig) -> dict[str, Effective]:
        """What each key this table leaves unset resolves to in a run against
        ``deployment``, and why -- ``--print-config`` writes it in place of
        ``# key is unset``: the priority ceiling and the app version from the
        deployment's own keys (the precedence ``hyper jobs worker`` applies)."""
        effective: dict[str, Effective] = {}
        if self.priority_ceiling is None:
            effective["priority_ceiling"] = (
                deployment.priority_ceiling,
                "the deployment's priority_ceiling",
            )
        if self.app_version is None:
            effective["app_version"] = (
                deployment.declared_app_version,
                "the deployment's app_version"
                if deployment.declared_app_version
                else "the deployment declares none: no version is advertised",
            )
        if self.app is None:
            effective["app"] = (
                None,
                "no application: these workers provide no resources, and a job "
                "whose task needs one is dead-lettered at claim, naming it",
            )
        return effective


def _non_negative(value: float, name: str) -> None:
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must be a finite number at or above 0, got {value!r}")


def _positive(value: float, name: str) -> None:
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a finite number above 0, got {value!r}")


@dataclass(frozen=True, slots=True)
class MonitorSettings:
    """What ``hyper jobs monitor`` runs: the ``[monitor]`` table of
    ``jobs.toml``, a ``JOBS_MONITOR_<FIELD>`` variable, or a flag -- one
    declaration for all three (``hyperdjango.command_config``), flags over
    variables over the file over these defaults, as ``[worker]`` is.

    An application's embedded queue sweeps by the same table
    (``configured_monitor_policy``), so a dedicated monitor and an embedded
    one never sweep differently. The liveness threshold is NOT here: it is the
    deployment's ``liveness_grace_seconds``, the one value the monitor acts
    on and the doctor, ``/metrics``, the dashboard and the workers page report
    by -- a monitor flag for it was the one place a run could disagree with
    them.
    """

    monitor_interval_seconds: Annotated[
        float,
        Option("Seconds between sweeps (the embedded monitor's interval too)"),
    ] = DEFAULT_MONITOR_INTERVAL_SECONDS
    claimed_grace_seconds: Annotated[
        float, Option("Age before a 'claimed' job counts as stuck and is requeued")
    ] = 300.0
    retention_days: Annotated[
        float,
        Option(
            "Delete terminal jobs (with their history, events, mailbox and "
            "checkpoints) older than this, plus the tables the job cascade "
            "cannot reach: emptied DAGs, schedule executions (each schedule "
            "keeps its latest) and retired worker registry rows. 0 keeps "
            "everything forever."
        ),
    ] = 30.0
    checkpoint_retention_days: Annotated[
        float,
        Option(
            "Delete the DXE checkpoints and streams of terminal jobs this long "
            "after they terminated, keeping the job itself. 0 keeps them as "
            "long as the job."
        ),
    ] = 1.0
    retention_batch_size: Annotated[
        int, Option("Rows deleted per retention batch (a cycle drains many batches)")
    ] = 1000
    retention_max_seconds: Annotated[
        float,
        Option(
            "Time budget per retention sweep per cycle. It drains its backlog "
            "until caught up or this runs out, so it can never delay timeout "
            "and dead-worker recovery."
        ),
    ] = 5.0
    app: Annotated[
        str | None,
        Option(
            "The application (module:variable) whose job modules, imported, "
            "declare the result stores (StoredResults) this monitor deletes "
            "stored results from when their job is gone. Unset: only the stores "
            "this process imports; rows of any other store are left for a "
            "monitor that declares it, and named in a warning."
        ),
    ] = None

    def __post_init__(self) -> None:
        _positive(self.monitor_interval_seconds, "monitor_interval_seconds")
        _non_negative(self.claimed_grace_seconds, "claimed_grace_seconds")
        _non_negative(self.retention_days, "retention_days")
        _non_negative(self.checkpoint_retention_days, "checkpoint_retention_days")
        _positive(self.retention_max_seconds, "retention_max_seconds")
        if self.retention_batch_size < 1:
            raise ValueError(
                f"retention_batch_size must be at least 1, got {self.retention_batch_size}"
            )


@dataclass(frozen=True, slots=True)
class SchedulerSettings:
    """What ``hyper jobs scheduler`` runs: the ``[scheduler]`` table of
    ``jobs.toml``, a ``JOBS_SCHEDULER_<FIELD>`` variable, or a flag -- one
    declaration for all three, as ``[worker]`` and ``[monitor]`` are."""

    scheduler_interval_seconds: Annotated[
        float,
        Option(
            "Seconds between scheduler passes: how late a schedule may fire "
            "(the embedded scheduler's interval too)"
        ),
    ] = DEFAULT_SCHEDULER_INTERVAL_SECONDS
    priority_ceiling: Annotated[
        int | None,
        Option(
            "The worker fleet's priority ceiling (`hyper jobs worker "
            "--priority-ceiling`). A schedule whose priority is above it is SKIPPED "
            "at fire time (a priority_ceiling row in its history) rather than "
            "minting jobs nobody will ever claim; a scheduler with a higher "
            "ceiling fires it. Unset: the deployment's priority_ceiling"
        ),
    ] = None

    def __post_init__(self) -> None:
        _positive(self.scheduler_interval_seconds, "scheduler_interval_seconds")
        if self.priority_ceiling is not None:
            check_priority_range(self.priority_ceiling, "priority_ceiling")

    def ceiling(self, deployment: JobsConfig) -> int:
        """The priority ceiling this scheduler fires under: its own, else the
        deployment's ``priority_ceiling``."""
        return (
            deployment.priority_ceiling
            if self.priority_ceiling is None
            else self.priority_ceiling
        )

    def unset_effective(self, deployment: JobsConfig) -> dict[str, Effective]:
        """What an unset key resolves to in a run against ``deployment``."""
        if self.priority_ceiling is not None:
            return {}
        return {
            "priority_ceiling": (
                deployment.priority_ceiling,
                "the deployment's priority_ceiling",
            )
        }


@dataclass(frozen=True, slots=True)
class JobsConfig(SiteConfig):
    """Everything a jobs deployment declares once for all its processes.

    Each field's ``#:`` comment is its entry in the generated configuration
    reference (``docs/jobs-configuration.md``,
    ``scripts/gen_jobs_config_reference.py``).
    """

    #: The priority ceiling the worker fleet runs with: ``hyper jobs worker``
    #: claims at or under it unless ``--priority-ceiling`` says otherwise, and the
    #: scheduler, ``web``, ``ws``, ``jobs enqueue`` and ``JobClient.from_config``
    #: refuse a job above it -- no worker would ever claim it. LOWER is MORE
    #: urgent.
    priority_ceiling: int = DEFAULT_PRIORITY_CEILING
    #: The application code version this deployment pins work to: ``hyper jobs
    #: worker`` advertises it (unless ``--app-version``) and a producer built
    #: with ``JobClient.from_config`` stamps it on every enqueue. Empty pins
    #: nothing: every worker claims every job.
    app_version: str = ""
    #: Seconds without a heartbeat before a worker counts as dead: ``hyper jobs
    #: monitor`` and an embedded queue's housekeeping requeue its jobs by it;
    #: the doctor, ``/metrics``, the workers page and the live dashboard report
    #: by it. At least twice ``[worker] heartbeat_interval_seconds``.
    liveness_grace_seconds: float = DEFAULT_LIVENESS_GRACE_SECONDS
    #: Seconds between the live dashboard feed's aggregate snapshots (the
    #: feed's whole database cost): the bundled front and ``hyper jobs ws``
    #: read it; ``--snapshot-interval-seconds`` overrides it for one server.
    snapshot_interval_seconds: float = DEFAULT_SNAPSHOT_INTERVAL_SECONDS
    #: The ``[db_params]`` table: connection parameters merged into the jobs
    #: database's URL (the ``JOB_ENGINE_DATABASE_URL`` setting, else the platform's)
    #: through the platform helper (``hyperdjango.connparams``) -- libpq's
    #: keywords only (``sslmode``, ``sslrootcert``, ``sslcert``,
    #: ``target_session_attrs``, ``passfile``, ``service``, ``options``, …).
    #: A key the native driver does not support, or one contradicting the URL
    #: (it refines the connection, it never names another database), is
    #: refused by name when the file loads; ``${NAME}`` references expand
    #: inside it like anywhere else.
    db_params: frozendict[str, ConnectParamValue] = frozendict()
    #: The ``[worker]`` table: what ``hyper jobs worker`` runs.
    worker: WorkerSettings = field(default_factory=WorkerSettings)
    #: The ``[monitor]`` table: what ``hyper jobs monitor`` and an embedded
    #: queue's housekeeping sweep by.
    monitor: MonitorSettings = field(default_factory=MonitorSettings)
    #: The ``[scheduler]`` table: what ``hyper jobs scheduler`` runs.
    scheduler: SchedulerSettings = field(default_factory=SchedulerSettings)

    def __post_init__(self) -> None:
        super().__post_init__()
        # Types are the loader's (hyperdjango.site_config refuses a value of
        # the wrong type, from the file or the environment, by name); what is
        # the engine's is the range a value must lie in.
        check_priority_range(self.priority_ceiling, "priority_ceiling")
        grace = self.liveness_grace_seconds
        if not math.isfinite(grace) or grace < 0:
            raise ValueError(
                f"liveness_grace_seconds must be a finite number of seconds "
                f"at or above 0, got {grace!r}"
            )
        check_snapshot_interval(self.snapshot_interval_seconds)
        check_db_params(self.db_params)
        # Both halves are this file's: the [worker] table's heartbeat and the
        # grace the monitor (and every reporting surface) judges it by.
        check_grace_covers_heartbeat(
            grace, self.worker.heartbeat_interval_seconds, "jobs config"
        )

    @property
    def declared_app_version(self) -> str | None:
        """The app version, or None when this deployment declares none."""
        return self.app_version or None


#: The keys a jobs.toml may hold at the top level: the engine's own fields.
#: The branding fields every SiteConfig carries are not among them -- nothing
#: in the job engine reads them, so a file setting one would look like it said
#: something.
KNOWN_TOP_LEVEL_KEYS: Final = frozenset(
    f.name for f in fields(JobsConfig) if f.init and not f.name.startswith("_")
) - frozenset(f.name for f in fields(SiteConfig))

#: The tables of jobs.toml that are a daemon's whole configuration, each read
#: by its command through ``hyperdjango.command_config.Configured`` (file,
#: ``JOBS_<TABLE>_<FIELD>``, flag) and by the deployment loader alike.
COMMAND_TABLES: Final[frozendict[str, type]] = frozendict(
    {
        "worker": WorkerSettings,
        "monitor": MonitorSettings,
        "scheduler": SchedulerSettings,
    }
)

#: The branding settings SiteConfig declares, which the job engine never reads.
_BRANDING_KEYS: Final = frozenset(
    f.name for f in fields(SiteConfig) if f.init and not f.name.startswith("_")
)


def environment_keys() -> frozenset[str]:
    """Every ``JOBS_*`` variable this file's loader reads: ``JOBS_<KEY>`` for a
    top-level key, ``JOBS_<TABLE>_<FIELD>`` for the ``[worker]``,
    ``[monitor]`` and ``[scheduler]`` tables."""
    keys = {f"{ENV_PREFIX}_{key.upper()}" for key in KNOWN_TOP_LEVEL_KEYS}
    for table, settings in COMMAND_TABLES.items():
        keys.update(
            f"{ENV_PREFIX}_{table.upper()}_{f.name.upper()}"
            for f in fields(settings)
            if f.init and not f.name.startswith("_")
        )
    return frozenset(keys)


def check_environment() -> None:
    """Refuse every ``JOBS_*`` environment variable the loader would not read
    (:class:`ConfigError` naming it): a name that is no key of the file (a
    typo, a retired key) used to be read by nothing while the operator
    believed it set something.

    ``JOBS_*`` is ``jobs.toml``'s namespace alone; the engine's platform
    settings are ``JOB_ENGINE_*``, set as ``HYPER_JOB_ENGINE_<NAME>``."""
    known = environment_keys()
    unknown = [name for name in environment_variables(ENV_PREFIX) if name not in known]
    if unknown:
        raise ConfigError(
            f"{unknown[0]} is set in the environment but names no jobs.toml key: "
            f"a {ENV_PREFIX}_<KEY> variable overrides one of "
            f"{', '.join(sorted(KNOWN_TOP_LEVEL_KEYS))} ({ENV_PREFIX}_WORKER_<FIELD> "
            f"a [worker] field); a job engine platform setting is "
            f"HYPER_{JOB_ENGINE_SETTING_PREFIX}<NAME>"
        )


def deployment_sources(filename: str) -> dict[str, str]:
    """Where each top-level key of this run's deployment takes its value from:
    its ``JOBS_<KEY>`` variable when set, else ``filename`` when the file says
    it, else the default -- the loader's own order, for ``--print-config``."""
    said: frozenset[str] = frozenset()
    path = Path(filename)
    if path.is_file():
        try:
            with path.open("rb") as fh:
                said = frozenset(tomllib.load(fh))
        except OSError, tomllib.TOMLDecodeError:
            said = frozenset()
    variables = frozenset(environment_variables(ENV_PREFIX))
    sources: dict[str, str] = {}
    for key in KNOWN_TOP_LEVEL_KEYS:
        variable = f"{ENV_PREFIX}_{key.upper()}"
        sources[key] = (
            variable
            if variable in variables
            else filename
            if key in said
            else "default"
        )
    return sources


def _check_file(path: Path) -> None:
    """Everything about the file the platform loader does not refuse.

    Raises :class:`ConfigError` naming the file and the problem.
    """
    filename = str(path)
    if path.suffix == ".py":
        raise ConfigError(
            f"{filename!r} is a Python file; a jobs config is TOML "
            f"(jobs.toml), read as data and never executed. Move the "
            f"same settings into TOML keys -- a value that varies per "
            f"deployment is an environment variable, {ENV_PREFIX}_ and the "
            f"key's name in capitals."
        )
    if not path.exists():
        raise ConfigError(f"{filename!r} doesn't exist")
    try:
        size = path.stat().st_size
    except OSError as e:
        raise ConfigError(f"Failed to read config file: {filename}: {e}") from e
    if size > _MAX_CONFIG_BYTES:
        raise ConfigError(
            f"{filename!r} is {size} bytes; a jobs config is refused above "
            f"{_MAX_CONFIG_BYTES} bytes (it is a settings file, not a dataset)"
        )
    try:
        with path.open("rb") as fh:
            raw = tomllib.load(fh)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"Failed to parse config file {filename}: {e}") from e
    except (OSError, UnicodeDecodeError, RecursionError) as e:
        # UnicodeDecodeError: a non-UTF-8 file; RecursionError: pathologically
        # nested TOML. Both arrive as ConfigError (RuntimeError) so the
        # `except RuntimeError` guard in every CLI entry point catches them.
        raise ConfigError(f"Failed to read config file: {filename}: {e}") from e

    retired = sorted(k for k in raw if k.lower() in RETIRED_KEYS)
    if retired:
        raise RetiredConfigKey(retired[0].lower(), filename)

    # Unknown keys, a top-level key written under a table header, and values
    # of the wrong type are the platform loader's to refuse (every SiteConfig
    # service gets the same refusals). The engine's own rule on top: the
    # branding settings every SiteConfig carries are not the engine's -- nothing
    # reads them, so a file setting one would look like it said something.
    branding = sorted(k for k in raw if k in _BRANDING_KEYS)
    if branding:
        raise ConfigError(
            f"{branding[0]!r} in {filename} is a site branding setting, which "
            f"the job engine does not read; its settings are "
            f"{', '.join(sorted(KNOWN_TOP_LEVEL_KEYS))}"
        )


def load_jobs_config(filename: str | None, *, must_exist: bool = True) -> JobsConfig:
    """This deployment's :class:`JobsConfig`.

    ``filename`` is the TOML file (``-c/--config``); None reads the
    environment and the defaults only. A file that does not exist is a
    :class:`ConfigError` when ``must_exist`` (the operator named it, or the
    daemon cannot run without one) and the environment and defaults
    otherwise (a DEFAULT path with no file behind it). Every problem with a
    file that does exist, and every invalid value -- from the file or from a
    ``JOBS_*`` variable -- is a :class:`ConfigError` naming it.
    """
    check_environment()
    path: Path | None = None
    if filename is not None and (must_exist or Path(filename).exists()):
        path = Path(filename)
        _check_file(path)
    try:
        return load_site_config(JobsConfig, ENV_PREFIX, path)
    except (ValueError, TypeError, FileNotFoundError) as e:
        # The loader's message already names the file and the key; only an
        # environment-only load needs its source said.
        message = str(e) if path is not None else f"the {ENV_PREFIX}_* environment: {e}"
        raise ConfigError(f"Invalid configuration in {message}") from e


def load_deployment_config(filename: str, *, named: bool) -> JobsConfig:
    """This deployment's configuration as an operator command reads it.

    ``filename`` is the ``-c/--config`` path and ``named`` whether the
    operator typed it: a NAMED file must exist, the default path need not (an
    absent default means "no config file"). Every refusal is a
    :class:`ConfigError` whose message is the sentence an operator reads --
    a retired key as itself, a file that cannot be used naming the file, and
    a refusal of the environment alone not naming a file nobody has.

    One home for those sentences, because two surfaces say them: every
    ``hyper jobs`` command (which fails on them) and the doctor's
    ``jobs/config`` check (which reports them).
    """
    try:
        return load_jobs_config(filename, must_exist=named)
    except RetiredConfigKey:
        raise
    except ConfigError as e:
        if named or Path(filename).exists():
            raise ConfigError(f"Cannot use config file {filename}: {e}") from e
        raise ConfigError(f"Cannot use the configuration: {e}") from e


__all__ = [
    "ANY_IMPORTABLE_JOB",
    "COMMAND_TABLES",
    "MonitorSettings",
    "SchedulerSettings",
    "WorkerSettings",
    "DEFAULT_CONFIG_PATH",
    "DEFAULT_MAX_AGE_SECONDS",
    "DEFAULT_MAX_DEPTH",
    "ENV_PREFIX",
    "KNOWN_TOP_LEVEL_KEYS",
    "RETIRED_KEYS",
    "ConfigError",
    "JobsConfig",
    "RetiredConfigKey",
    "load_deployment_config",
    "check_environment",
    "check_job_packages",
    "deployment_sources",
    "environment_keys",
    "check_snapshot_interval",
    "load_jobs_config",
]
