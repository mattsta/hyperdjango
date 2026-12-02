"""The job engine's health checks, as the platform doctor's ``jobs`` category.

``hyper doctor --category jobs`` runs them, and so does ``hyper jobs
doctor``, which is that same run with this deployment's ``-c/--config``,
``--database`` and backlog thresholds (:func:`run_scoped`). The config
path and the thresholds are the platform's declared doctor options
``jobs.config``, ``jobs.max_depth`` and ``jobs.max_age_seconds``, so
``hyper doctor --opt jobs.max_depth=50000`` sets the same number
``hyper jobs doctor --max-depth 50000`` does. The checks are registered with the platform's ``@doctor_check`` and reach ``hyper doctor``
through ``hyperdjango.doctor.PLATFORM_CHECK_MODULES``; there is
one implementation of each check, and the report, the JSON and the exit code
are the platform's.

THE CHECKS are the ``@doctor_check`` functions below, in the order they run;
each one's docstring says what it asks and what its WARN/FAIL means. That
docstring is the one description: ``hyper doctor --list --category jobs``
prints the list from the registry, and ``docs/doctor.md`` and the job
engine's troubleshooting table are generated from it.

FAIL is reserved for "the platform cannot function"; losing capacity and
workload problems are WARNs (each check says why where it stands).

ONE CONNECTION PER RUN. Each check's question is a read of its own (the
``_read_*`` function beside it), and the first check of a run asks them all on
one connection to the run's jobs database (:func:`run_database_url`), which
is then closed: a connection per check would multiply the one cost that dominates a
health check on a loaded host. Each read still stands alone. A run without a
database (``--no-db``, or none configured) SKIPs every check that reads one;
a database that cannot be reached is the ``database`` check's FAIL and every
other read's SKIP. A read whose query addresses an object this database's
schema does not have SKIPs naming it -- the ``schema`` check has already
FAILed saying what differs -- rather than ending the report in a traceback,
and every read whose query still runs answers truthfully. A read that raises
anything else is reported by the platform as that check's crash, and only
that check's. The checks that judge liveness read this deployment's
``liveness_grace_seconds`` (THE number ``hyper jobs monitor`` sweeps by), and SKIP
when the configuration is unusable.

AN UNSCOPED RUN. ``hyper doctor`` with no ``--category`` runs every installed
category against whatever database it was pointed at, and most of those are
not job databases. A database with no jobs table at all is therefore a
SKIP of ``schema`` in an unscoped run and a FAIL when the run asked about
jobs (``--category jobs``, which ``hyper jobs doctor`` always does).

WHY SOME READS ARE SQL HERE AND NOT ``AdminAPI``. A health check is not an
admin operation, and three kinds of its probes cannot come from the API:
plan-pinned probes whose COST is the point (a doctor that scans the job table
on a production install is a doctor nobody runs twice -- each names the index
it rides), probes whose SHAPE the API does not return (``job_threads`` NAMES
the stuck workers; ``worker_stats`` only counts them), and catalog and server
checks (schema shape, triggers, NOTIFY saturation), whose answers
:mod:`hyperdjango.jobs.schema` owns. Everything else goes through the API: the live
worker count is ``worker_stats`` and the unclaimable sweep is
``unclaimable_jobs``, because a second computation of a number the platform
already computes is a second answer for the operator to reconcile.
"""

import asyncio
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.db import DatabaseError
from hyperdjango.deadlines import registered_kinds
from hyperdjango.doctor import (
    CheckResult,
    CheckStatus,
    DoctorContext,
    DoctorReport,
    doctor_check,
    doctor_option,
    run_doctor,
)
from hyperdjango.immortal import immortal
from hyperdjango.urlsafe import redact_url_password, redact_urls_in_text

from . import db, schema
from .admin_api import AdminAPI
from .config import (
    DEFAULT_CONFIG_PATH,
    DEFAULT_MAX_AGE_SECONDS,
    DEFAULT_MAX_DEPTH,
    ConfigError,
    JobsConfig,
    load_deployment_config,
)
from .dags import SETTLEABLE_VERDICT_SQL
from .dxe import WAIT_ANSWERED_SQL

#: The doctor category every jobs check registers under.
CATEGORY: Final = "jobs"


doctor_option(
    CATEGORY,
    "config",
    type=str,
    default="",
    help="The deployment's jobs config file, which must then exist; empty "
    f"reads {DEFAULT_CONFIG_PATH} when present, else the JOBS_* environment",
)
doctor_option(
    CATEGORY,
    "max_depth",
    type=int,
    default=DEFAULT_MAX_DEPTH,
    help="WARN when a queue's runnable backlog exceeds this many jobs",
)
doctor_option(
    CATEGORY,
    "max_age_seconds",
    type=int,
    default=DEFAULT_MAX_AGE_SECONDS,
    help="WARN when a queue's oldest runnable job is older than this many seconds",
)


@dataclass(frozen=True, slots=True)
class DoctorOptions:
    """What one run of the checks is told beyond the platform's context.

    ``hyper doctor`` runs on the declared defaults unless given ``--opt``:
    the config at the default path (an absent default means "no config
    file") and the default thresholds. ``hyper jobs doctor`` passes its
    ``-c/--config`` and threshold flags.
    """

    config_path: str = DEFAULT_CONFIG_PATH
    #: Whether the operator NAMED ``config_path``: a named file must exist.
    config_named: bool = False
    #: WARN when a queue's runnable backlog exceeds this many jobs.
    max_depth: int = DEFAULT_MAX_DEPTH
    #: WARN when a queue's oldest runnable job is older than this many seconds.
    max_age_seconds: int = DEFAULT_MAX_AGE_SECONDS

    @classmethod
    def of(cls, ctx: DoctorContext) -> DoctorOptions:
        """The run's options, from the platform's declared doctor options."""
        named = ctx.option_str(f"{CATEGORY}.config")
        return cls(
            config_path=named or DEFAULT_CONFIG_PATH,
            config_named=bool(named),
            max_depth=ctx.option_int(f"{CATEGORY}.max_depth"),
            max_age_seconds=ctx.option_int(f"{CATEGORY}.max_age_seconds"),
        )

    def as_doctor_options(self) -> dict[str, str]:
        """These options as ``run_doctor(options=)`` values."""
        values = {
            f"{CATEGORY}.max_depth": str(self.max_depth),
            f"{CATEGORY}.max_age_seconds": str(self.max_age_seconds),
        }
        if self.config_named:
            values[f"{CATEGORY}.config"] = self.config_path
        return values


def run_scoped(
    options: DoctorOptions, *, database_url: str, output_format: str
) -> DoctorReport:
    """Run the platform doctor scoped to this category, under ``options``.

    ``hyper jobs doctor`` is this call: the platform's runner, renderer
    (``terminal``, ``json`` or ``ci``) and report, with this deployment's
    configuration and thresholds as the run's declared doctor options.
    """
    survey_token = _surveyed.set(None)
    try:
        return run_doctor(
            database_url=database_url,
            output_format=output_format,
            category_filter=CATEGORY,
            options=options.as_doctor_options(),
        )
    finally:
        _surveyed.reset(survey_token)


def _result(
    name: str, status: CheckStatus, message: str, *, detail: str = "", hint: str = ""
) -> CheckResult:
    return CheckResult(
        name=name,
        category=CATEGORY,
        status=status,
        message=message,
        detail=detail,
        hint=hint,
    )


# =========================================================================
# The configuration a run judges by
# =========================================================================


@dataclass(frozen=True, slots=True)
class _Deployment:
    """The run's configuration, or the sentence saying why it is unusable."""

    config: JobsConfig | None
    problem: str
    source: str


def _deployment(options: DoctorOptions) -> _Deployment:
    path = options.config_path
    source = (
        f"config file {path}"
        if options.config_named or Path(path).exists()
        else "no config file: the JOBS_* environment and the defaults"
    )
    try:
        config = load_deployment_config(path, named=options.config_named)
    except ConfigError as e:
        return _Deployment(config=None, problem=str(e), source=source)
    return _Deployment(config=config, problem="", source=source)


# =========================================================================
# One run's reads, on one connection
# =========================================================================


@dataclass(frozen=True, slots=True)
class _Run:
    """What every read of one run is given."""

    database: Database
    options: DoctorOptions
    #: The run asked about jobs (``--category jobs``).
    scoped: bool
    #: This deployment's configuration; None when it is unusable, in which
    #: case no read that needs it (``_Read.needs_config``) runs.
    config: JobsConfig | None
    #: The schema's difference from the models, read once for the two checks
    #: that report it; None when reading it failed (``_Read.needs_schema``
    #: reads then answer with that failure).
    schema_status: schema.SchemaStatus | None

    def api(self) -> AdminAPI:
        """The AdminAPI built the one way: on this deployment's liveness grace
        and ceiling, so a verdict on a worker here is the one ``hyper jobs
        workers`` gives and the one ``hyper jobs monitor`` is about to act on."""
        if self.config is None:
            raise RuntimeError("a read that needs the configuration ran without it")
        return AdminAPI(
            self.database,
            priority_ceiling=self.config.priority_ceiling,
            liveness_grace_seconds=self.config.liveness_grace_seconds,
        )

    def status(self) -> schema.SchemaStatus:
        if self.schema_status is None:
            raise RuntimeError("a read that needs the schema status ran without it")
        return self.schema_status


type _ReadFn = Callable[[_Run], Awaitable[CheckResult]]


@dataclass(frozen=True, slots=True)
class _Read:
    """One check's read: the question it asks the database."""

    name: str
    read: _ReadFn
    #: Judges by the deployment's configuration (the liveness grace).
    needs_config: bool = False
    #: Reports from the schema status the run read once.
    needs_schema: bool = False


@dataclass(frozen=True, slots=True)
class _Outcome:
    """A read's answer, or the exception its check raises to the platform
    (which reports it as that check's crash)."""

    result: CheckResult | None = None
    error: BaseException | None = None


@dataclass(frozen=True, slots=True)
class _Survey:
    """Every read of one run: the connection's verdict and each answer."""

    database: CheckResult
    outcomes: frozendict[str, _Outcome]


def _connect_failure(url: str, e: BaseException) -> str:
    """What could not be reached and why, the password withheld."""
    return (
        f"Failed to connect to the database at {redact_url_password(url)}: "
        f"{redact_urls_in_text(str(e))}"
    )


def _schema_skip(name: str, e: DatabaseError) -> _Outcome:
    """The object this read addresses is missing. The schema check has
    already FAILed naming every difference; answering here would mean a
    traceback, and a report that ends in one is worse than one that says
    which check could not run and why."""
    return _Outcome(
        result=_result(
            name,
            CheckStatus.SKIP,
            "not checked: the schema is missing what this check reads "
            "(see jobs/schema)",
            detail=str(e),
            hint=schema.SETUP_REMEDY,
        )
    )


async def _attempt(
    read: _Read,
    run: _Run,
    deployment: _Deployment,
    status_error: DatabaseError | None,
) -> _Outcome:
    if read.needs_config and run.config is None:
        return _Outcome(
            result=_result(
                read.name,
                CheckStatus.SKIP,
                "not checked: the configuration is unusable (see jobs/config)",
                detail=deployment.problem,
            )
        )
    if read.needs_schema and status_error is not None:
        if schema.is_schema_error(status_error):
            return _schema_skip(read.name, status_error)
        return _Outcome(error=status_error)
    try:
        return _Outcome(result=await read.read(run))
    except DatabaseError as e:
        if schema.is_schema_error(e):
            return _schema_skip(read.name, e)
        return _Outcome(error=e)
    # blind-except: a read is an arbitrary probe; whatever it raises becomes its own check's crash in the report (the platform's runner reports it), never the end of every other check's answer.
    except Exception as e:
        return _Outcome(error=e)


async def _take_survey(url: str, options: DoctorOptions, scoped: bool) -> _Survey:
    deployment = _deployment(options)
    try:
        database = await db.open_database(url, min_size=1)
    # blind-except: any failure to reach the database (refused, unresolvable host, malformed URL, authentication) is the `database` check's FAIL, named, and every read's SKIP -- never a traceback.
    except Exception as e:
        failure = _connect_failure(url, e)
        return _Survey(
            database=_result(
                "database",
                CheckStatus.FAIL,
                "database unreachable",
                detail=failure,
                hint="Check the jobs database (HYPER_JOB_ENGINE_DATABASE_URL, "
                "else DATABASE_URL; or hyper jobs --database) and that "
                "PostgreSQL accepts connections; every other jobs check "
                "SKIPs until it connects.",
            ),
            outcomes=frozendict(
                {
                    read.name: _Outcome(
                        result=_result(
                            read.name,
                            CheckStatus.SKIP,
                            "not checked: the database is unreachable "
                            "(see jobs/database)",
                            detail=failure,
                        )
                    )
                    for read in _READS
                }
            ),
        )
    try:
        status: schema.SchemaStatus | None = None
        status_error: DatabaseError | None = None
        try:
            status = await schema.status(database)
        except DatabaseError as e:
            status_error = e
        run = _Run(
            database=database,
            options=options,
            scoped=scoped,
            config=deployment.config,
            schema_status=status,
        )
        outcomes = {
            read.name: await _attempt(read, run, deployment, status_error)
            for read in _READS
        }
    finally:
        await database.disconnect()
    return _Survey(
        database=_result(
            "database",
            CheckStatus.PASS,
            "database connected",
            detail=schema.describe_db_target(url),
        ),
        outcomes=frozendict(outcomes),
    )


@dataclass(frozen=True, slots=True)
class _Surveyed:
    """The survey of the run ``ctx`` belongs to. Kept by identity: each
    platform run builds one DoctorContext, so a later run never reads an
    earlier run's answers."""

    ctx: DoctorContext
    survey: _Survey


#: The current run's survey, taken by whichever of its checks asks first. A
#: context variable because the platform calls each check in turn, in the
#: same context, with nothing but the DoctorContext.
_surveyed: ContextVar[_Surveyed | None] = immortal(
    ContextVar("jobs_doctor_survey", default=None)
)


def run_database_url(ctx: DoctorContext) -> str:
    """The database this run's checks read: the jobs database every jobs
    surface resolves (``db.jobs_database_url``) -- the run's own when it was
    NAMED (``hyper doctor --database``, ``hyper jobs doctor`` which
    resolves it itself), else the ``JOB_ENGINE_DATABASE_URL`` setting, else the
    platform's database the run was handed -- with the deployment's
    ``[db_params]`` merged in. A configuration that cannot be used is merged
    in as nothing (the ``config`` check reports it)."""
    if ctx.database_url_explicit:
        return ctx.database_url
    config = _deployment(DoctorOptions.of(ctx)).config
    db_params = config.db_params if config is not None else db.NO_DB_PARAMS
    return db.jobs_database_url(None, db_params) or ctx.database_url


def _no_database(ctx: DoctorContext, name: str) -> CheckResult | None:
    """The SKIP for a run that has no database, or None when it has one."""
    if ctx.skip_db:
        return _result(name, CheckStatus.SKIP, "database checks skipped (--no-db)")
    if not run_database_url(ctx):
        return _result(name, CheckStatus.SKIP, "no database for this run")
    return None


def _survey(ctx: DoctorContext) -> _Survey:
    held = _surveyed.get()
    if held is not None and held.ctx is ctx:
        return held.survey
    survey = asyncio.run(
        _take_survey(
            run_database_url(ctx),
            DoctorOptions.of(ctx),
            ctx.category_filter == CATEGORY,
        )
    )
    _surveyed.set(_Surveyed(ctx=ctx, survey=survey))
    return survey


def _answer(ctx: DoctorContext, name: str) -> list[CheckResult]:
    """Check ``name``'s finding for this run."""
    skipped = _no_database(ctx, name)
    if skipped is not None:
        return [skipped]
    outcome = _survey(ctx).outcomes[name]
    if outcome.error is not None:
        raise outcome.error
    if outcome.result is None:
        raise RuntimeError(
            f"{CATEGORY}/{name}: a read produced neither answer nor error"
        )
    return [outcome.result]


# =========================================================================
# database, config
# =========================================================================


@doctor_check(CATEGORY, "database", order=10)
def check_database(ctx: DoctorContext) -> list[CheckResult]:
    """Can the run's database be reached? FAIL when it cannot: nothing in a
    job platform works without it, and every other check here SKIPs."""
    skipped = _no_database(ctx, "database")
    if skipped is not None:
        return [skipped]
    return [_survey(ctx).database]


@doctor_check(CATEGORY, "config", order=20)
def check_config(ctx: DoctorContext) -> list[CheckResult]:
    """Is this deployment's configuration usable?

    A config the operator named, or one at the default path, is the
    deployment's declaration of its fleet's numbers (``priority_ceiling``,
    ``liveness_grace_seconds``). One that cannot be used is refused by name,
    as ``hyper jobs worker``, ``hyper jobs monitor`` and ``hyper jobs scheduler`` refuse it -- a doctor that
    ran on the defaults instead would judge liveness by a number the monitor
    is not using. Reported as a config problem, never as the database's.
    """
    deployment = _deployment(DoctorOptions.of(ctx))
    config = deployment.config
    if config is None:
        return [
            _result(
                "config",
                CheckStatus.FAIL,
                f"configuration unusable: {deployment.problem}",
                detail=deployment.source,
                hint="Fix the file or the JOBS_* variable it names; every "
                "pj process refuses the same configuration.",
            )
        ]
    return [
        _result(
            "config",
            CheckStatus.PASS,
            f"configuration usable (liveness grace "
            f"{config.liveness_grace_seconds:g}s, priority ceiling "
            f"{config.priority_ceiling})",
            detail=deployment.source,
        )
    ]


# =========================================================================
# schema, triggers
# =========================================================================

#: How many differences the schema check names before summarising. A
#: database a release behind can differ in dozens of places; the operator
#: needs to see that it is not as declared and what to run, not a wall of
#: catalog names.
DOCTOR_MISSING_NAMED: Final = 5


def schema_drift_summary(status: schema.SchemaStatus) -> str:
    """The schema check's FAIL message for a schema that is not what the
    models declare (its triggers aside: they have a check of their own).

    The remedy is the result's hint and conditional (``SchemaStatus.remedy``):
    the check must not prescribe a command that will refuse. ``hyper setup``
    brings every table, function and view to its declaration, but a change
    whose rows would not convert or would violate it is refused by name, and
    only an operator can decide those.
    """
    problems = status.problems(triggers=False)
    named = "; ".join(problems[:DOCTOR_MISSING_NAMED])
    if len(problems) > DOCTOR_MISSING_NAMED:
        named += f"; and {len(problems) - DOCTOR_MISSING_NAMED} more"
    return (
        f"schema installed, but {len(problems)} difference(s) from the models: {named}"
    )


async def _read_schema(run: _Run) -> CheckResult:
    state = run.status()
    if state.absent:
        if not run.scoped:
            return _result(
                "schema",
                CheckStatus.SKIP,
                "no jobs schema in this database",
                detail="not a job database, or never set up: "
                "`hyper doctor --category jobs` reports it as a FAIL; "
                f"{schema.SETUP_REMEDY}",
            )
        return _result(
            "schema",
            CheckStatus.FAIL,
            "schema not installed",
            hint=schema.SETUP_REMEDY,
        )
    if state.problems(triggers=False):
        return _result(
            "schema",
            CheckStatus.FAIL,
            schema_drift_summary(state),
            hint=state.remedy,
        )
    return _result(
        "schema",
        CheckStatus.PASS,
        f"schema installed as the models declare it ({len(schema.TABLES)} tables)",
    )


@doctor_check(CATEGORY, "schema", order=30)
def check_schema(ctx: DoctorContext) -> list[CheckResult]:
    """Can the code that is running address this database?

    That is the SHAPE -- every table, column, constraint, index, function and
    view the models declare -- read out of the catalog by the platform's own
    comparison (``schema.status``: the repair plans and declared-object drift
    ``hyper setup`` acts on), never a recorded version, which is exactly what
    a database installed from a different revision lies about.
    """
    return _answer(ctx, "schema")


async def _read_triggers(run: _Run) -> CheckResult:
    state = run.status()
    if state.absent:
        return _result(
            "triggers",
            CheckStatus.SKIP,
            "triggers not checked: no jobs schema in this database",
        )
    drift = state.trigger_drift
    if drift:
        return _result(
            "triggers",
            CheckStatus.FAIL,
            "triggers not as declared: "
            + ", ".join(f"{d.name}: {d.detail}" for d in drift),
            hint=schema.SETUP_REMEDY,
        )
    return _result(
        "triggers",
        CheckStatus.PASS,
        f"all schema triggers present ({len(schema.TRIGGERS)})",
    )


@doctor_check(CATEGORY, "triggers", order=40)
def check_triggers(ctx: DoctorContext) -> list[CheckResult]:
    """Is every trigger the models declare (``schema.TRIGGERS``) present and
    as declared?

    A check of its own because nothing raises when one is missing: the
    platform just stops doing something. A dropped ``jorb_history_record``
    loses the audit trail silently; a dropped NOTIFY trigger degrades every
    waiter to its polling fallback.
    """
    return _answer(ctx, "triggers")


# =========================================================================
# notify_queue
# =========================================================================

# Fill fractions of PostgreSQL's shared async-NOTIFY queue at which the check
# stops calling it healthy. The queue is server-wide and bounded, and it
# drains only as fast as the SLOWEST connected listener -- so a single
# listening session that has stopped consuming fills it for everyone. At 1.0
# every transaction that issues a NOTIFY fails, and the job engine issues one on
# enqueue, on every state transition, and on completion: no job can be
# enqueued or completed anywhere in the system.
#
# The thresholds are low on purpose. This is a cliff, not a gradient --
# nothing degrades on the way up, so the only useful warning is an early one.
DOCTOR_NOTIFY_WARN: Final = 0.25
DOCTOR_NOTIFY_FAIL: Final = 0.5

# What to actually DO about it, since the number alone tells an operator
# nothing. There is no volume lever left to pull: the per-transition dashboard
# feed that used to be the obvious thing to disable is gone (the websocket
# server polls aggregates instead), and every remaining channel is gated on a
# consumer that has registered demand -- so what is in the queue is what
# somebody asked for, and all of it is load-bearing. That makes this check
# purely a consumer problem: something LISTENed and stopped reading.
DOCTOR_NOTIFY_REMEDY: Final = (
    "a listening session has stopped draining it -- find it with "
    '"SELECT pid, state, query FROM pg_stat_activity WHERE wait_event = '
    "'NotifyQueue' OR query ILIKE '%LISTEN%'\" and disconnect it. There is no "
    "volume to trim: every remaining channel is demand-gated, so anything in "
    "the queue has a consumer waiting for it (enqueue/done/cancel/event are "
    "all load-bearing and must stay enabled)"
)


def notify_queue_verdict(usage: float) -> CheckResult:
    """Grade a NOTIFY-queue fill fraction into the ``notify_queue`` finding.

    Split out from the read so the thresholds are testable: the queue is
    server-wide and 8GB by default, so no test can honestly fill it, and a
    check whose WARN and FAIL branches have never been executed is a check
    that has not been written.
    """
    full = f"NOTIFY queue {usage:.1%} full"
    if usage > DOCTOR_NOTIFY_FAIL:
        return _result(
            "notify_queue",
            CheckStatus.FAIL,
            f"{full} -- at 100% every enqueue and completion fails platform-wide",
            hint=DOCTOR_NOTIFY_REMEDY,
        )
    if usage >= DOCTOR_NOTIFY_WARN:
        return _result(
            "notify_queue",
            CheckStatus.WARN,
            f"{full}, and it should be near empty",
            hint=DOCTOR_NOTIFY_REMEDY,
        )
    return _result("notify_queue", CheckStatus.PASS, full)


async def _read_notify_queue(run: _Run) -> CheckResult:
    usage = await run.database.query_val("SELECT pg_notification_queue_usage()")
    return notify_queue_verdict(float(usage or 0.0))


@doctor_check(CATEGORY, "notify_queue", order=50)
def check_notify_queue(ctx: DoctorContext) -> list[CheckResult]:
    """How full is the server's NOTIFY queue? Next to the triggers that fill
    it, and before anything about jobs: when this one goes, nothing else in
    the report can still be true -- enqueue and completion fail outright."""
    return _answer(ctx, "notify_queue")


# =========================================================================
# workers, job_threads
# =========================================================================


async def _read_workers(run: _Run) -> CheckResult:
    api = run.api()
    grace = api.liveness_grace_seconds
    live = (await api.worker_stats())["workers_live"]
    if not live:
        return _result(
            "workers", CheckStatus.WARN, f"no live workers seen in last {grace:g}s"
        )
    return _result(
        "workers", CheckStatus.PASS, f"{live} live worker(s) seen in last {grace:g}s"
    )


@doctor_check(CATEGORY, "workers", order=60)
def check_workers(ctx: DoctorContext) -> list[CheckResult]:
    """Is any worker alive, judged by THE liveness threshold ``hyper jobs monitor``
    sweeps with -- this deployment's ``liveness_grace_seconds``, not a
    constant? A literal here once drifted from ``--liveness-grace-seconds`` and called
    live workers dead.

    WARN, not FAIL: losing capacity is not the platform failing to function.
    Counted by ``AdminAPI.worker_stats``, exactly, because a second spelling
    of "workers with a fresh heartbeat" is a second answer to reconcile.
    """
    return _answer(ctx, "workers")


# A worker that is registered, heartbeating, and claiming nothing. WARN and
# not FAIL, deliberately, and the ladder this category already uses is the
# argument: FAIL is reserved for "the platform cannot function" (no schema, a
# schema not as declared, missing NOTIFY triggers, a NOTIFY queue past half
# full), while losing capacity is a WARN -- "no live workers AT ALL" is a WARN.
# One worker of ten refusing to claim cannot be graver than all ten being
# gone. It is also self-healing by construction: the abandoned threads finish
# on their own and the worker resumes, so a FAIL would exit 1 on a condition
# that may already be over, and the exit code is what wakes people up. If the
# refusal really is costing throughput, the queues check says so in the unit
# that matters, from the queue's side.
DOCTOR_THREADS_REMEDY: Final = (
    "they heartbeat normally and count as live capacity, but they claim "
    "nothing: synchronous jobs that exceeded their deadline left threads "
    "behind, and a running thread cannot be interrupted. A worker whose pool "
    "is full of them refuses to claim rather than admit a job it cannot "
    "start, and recovers by itself once they finish. If it does not recover, "
    'find the job class ("hyper jobs dead-letters list", error "Job timed out") and give '
    "it a shorter timeout, an interruptible implementation, or its own queue "
    "and worker -- raising --job-threads only buys tolerance, it does not "
    "make those threads stoppable"
)

#: How many stuck workers the check names before summarising. Enough to see
#: whether it is one bad host or the whole fleet, short enough to stay one
#: report line.
DOCTOR_THREADS_NAMED: Final = 3


@dataclass(frozen=True, slots=True)
class StuckWorker:
    """A live worker whose every job thread is abandoned."""

    id: int
    host: str
    pid: int
    queue: str
    job_threads: int
    job_threads_abandoned: int


def stuck_worker_summary(rows: list[StuckWorker]) -> str:
    """Name the workers that are refusing to claim, for the WARN message."""
    named = "; ".join(
        f"worker {r.id} ({r.host}:{r.pid}, queue {r.queue}) "
        f"{r.job_threads_abandoned}/{r.job_threads} job threads abandoned"
        for r in rows[:DOCTOR_THREADS_NAMED]
    )
    if len(rows) > DOCTOR_THREADS_NAMED:
        named += f"; and {len(rows) - DOCTOR_THREADS_NAMED} more"
    return named


async def _read_job_threads(run: _Run) -> CheckResult:
    api = run.api()
    grace = api.liveness_grace_seconds
    live = (await api.worker_stats())["workers_live"]
    # One row per worker, filtered on the live predicate jorb_worker_live_idx
    # exists for: bounded by fleet size, never by the job table.
    rows = await run.database.query(
        """
        SELECT id, host, pid, queue, job_threads, job_threads_abandoned
        FROM jorb_worker
        WHERE shutdown_at IS NULL
          AND last_seen_at > now() - make_interval(secs => $1)
          AND job_threads > 0
          AND job_threads_abandoned >= job_threads
        ORDER BY id
        """,
        grace,
    )
    stuck = [
        StuckWorker(
            id=r["id"],
            host=r["host"],
            pid=r["pid"],
            queue=r["queue"],
            job_threads=r["job_threads"],
            job_threads_abandoned=r["job_threads_abandoned"],
        )
        for r in rows
    ]
    if stuck:
        return _result(
            "job_threads",
            CheckStatus.WARN,
            f"{len(stuck)} of {live} live worker(s) not claiming -- "
            f"{stuck_worker_summary(stuck)}",
            hint=DOCTOR_THREADS_REMEDY,
        )
    return _result("job_threads", CheckStatus.PASS, f"{live} live worker(s) claiming")


@doctor_check(CATEGORY, "job_threads", order=70)
def check_job_threads(ctx: DoctorContext) -> list[CheckResult]:
    """Live workers that are claiming nothing.

    Next to ``workers`` because it is that count that is misleading: these
    workers are IN it. Every other health signal -- the heartbeat, /metrics,
    the dashboard, the workers check -- reads them as capacity. Not
    ``AdminAPI.job_thread_stats``, which is the fleet-wide aggregate: this
    finding has to NAME the stuck workers so the operator knows which hosts to
    restart. The grace is the same object either way.
    """
    return _answer(ctx, "job_threads")


# =========================================================================
# queues
# =========================================================================

#: How many over-threshold queues the WARN message names, and how many
#: queues the detail lists, before summarising.
DOCTOR_QUEUES_NAMED: Final = 5
DOCTOR_QUEUES_LISTED: Final = 20


@dataclass(frozen=True, slots=True)
class QueueBacklog:
    """One queue's queued work: runnable now, and deferred to the future."""

    queue: str
    backlog_depth: int
    deferred: int
    backlog_oldest_age_seconds: float

    def summary(self) -> str:
        text = (
            f"queue {self.queue}: depth {self.backlog_depth}, "
            f"oldest runnable {self.backlog_oldest_age_seconds:.0f}s"
        )
        if self.deferred:
            text += f", {self.deferred} deferred to the future"
        return text


def _named(items: list[str], limit: int) -> str:
    text = "; ".join(items[:limit])
    if len(items) > limit:
        text += f"; and {len(items) - limit} more"
    return text


async def _read_queues(run: _Run) -> CheckResult:
    max_depth = run.options.max_depth
    max_age = run.options.max_age_seconds
    thresholds = f"thresholds: depth {max_depth}, age {max_age}s"
    rows = await run.database.query("""
        SELECT queue,
               COUNT(*) FILTER (WHERE run_at <= now()) AS backlog_depth,
               COUNT(*) FILTER (WHERE run_at > now()) AS deferred,
               EXTRACT(EPOCH FROM (now() - MIN(run_at)
                   FILTER (WHERE run_at <= now())))
                   AS backlog_oldest_age_seconds
        FROM jorb
        WHERE state = 'queued'
        GROUP BY queue
        ORDER BY queue
    """)
    if not rows:
        return _result("queues", CheckStatus.PASS, "no queued jobs")
    backlogs = [
        QueueBacklog(
            queue=r["queue"],
            backlog_depth=int(r["backlog_depth"]),
            deferred=int(r["deferred"]),
            backlog_oldest_age_seconds=max(
                float(r["backlog_oldest_age_seconds"] or 0.0), 0.0
            ),
        )
        for r in rows
    ]
    listed = _named([b.summary() for b in backlogs], DOCTOR_QUEUES_LISTED)
    over = [
        b.summary()
        for b in backlogs
        if b.backlog_depth > max_depth or b.backlog_oldest_age_seconds > max_age
    ]
    if over:
        return _result(
            "queues",
            CheckStatus.WARN,
            f"{len(over)} of {len(backlogs)} queue(s) over the backlog "
            f"thresholds ({thresholds}): {_named(over, DOCTOR_QUEUES_NAMED)}",
            detail=listed,
            hint="Start more workers on the queue (hyper jobs worker --queue Q), or find "
            "what is slowing the ones it has (hyper jobs queues show Q).",
        )
    return _result(
        "queues",
        CheckStatus.PASS,
        f"{len(backlogs)} queue(s) within the backlog thresholds ({thresholds})",
        detail=listed,
    )


@doctor_check(CATEGORY, "queues", order=80)
def check_queues(ctx: DoctorContext) -> list[CheckResult]:
    """Is any queue's backlog too deep or too old?

    RUNNABLE work only: a row whose run_at is in the future is deliberately
    deferred (retry backoff, a batch scheduled for next week), and counting it
    as backlog would trip the WARN operators alert on while nothing is wrong.
    Deferred work is reported as information, never alarm. Both thresholds are
    exclusive: a queue AT ``max_depth`` passes. One finding for every queue:
    the message names the queues over a threshold, the detail lists them all.
    """
    return _answer(ctx, "queues")


# =========================================================================
# lane_limits, backfill: a feature switched on that does nothing
# =========================================================================


async def _read_lane_limits(run: _Run) -> CheckResult:
    unscoped = await run.database.query("""
        SELECT name FROM jorb_queue
        WHERE COALESCE(lane_limits, FALSE)
          AND max_active_jobs IS NULL
          AND rate_limit IS NULL
        ORDER BY name
    """)
    if unscoped:
        return _result(
            "lane_limits",
            CheckStatus.WARN,
            f"{len(unscoped)} queue(s) set lane_limits with neither "
            f"max_active_jobs nor rate_limit, so there is nothing to "
            f"re-scope and every lane is unlimited: "
            f"{', '.join(q['name'] for q in unscoped)}",
            hint="lane_limits does not cap anything by itself -- it makes "
            "the two limits count per lane instead of per queue. Set "
            "one (hyper jobs queues limits NAME --max-active-jobs N), or clear "
            "the flag (--no-lane-limits)",
        )
    return _result(
        "lane_limits",
        CheckStatus.PASS,
        "every queue with lane_limits has a limit to scope",
    )


@doctor_check(CATEGORY, "lane_limits", order=90)
def check_lane_limits(ctx: DoctorContext) -> list[CheckResult]:
    """A queue that asked for per-lane limits and set no limits.

    The one queue-control setting that does NOTHING on its own:
    lane_limits does not cap anything, it RE-SCOPES the caps --
    max_active_jobs and rate_limit count per distinct lane instead
    of per queue. With neither set there is nothing to re-scope, so the flag
    is on, the operator believes tenants are isolated, and every lane is
    unlimited. Invisible otherwise: `queues show` prints `Lane Limits:
    yes` and is telling the truth about the column.
    """
    return _answer(ctx, "lane_limits")


async def _read_backfill(run: _Run) -> CheckResult:
    inert = await run.database.query("""
        SELECT name, backfill_limit, max_active_runs
        FROM jorb_schedule
        WHERE enabled
          AND backfill_limit > 0
          AND backfill_limit + 1 > max_active_runs
        ORDER BY name
    """)
    if inert:
        return _result(
            "backfill",
            CheckStatus.WARN,
            f"{len(inert)} enabled schedule(s) whose backfill cannot land "
            f"in full: "
            + ", ".join(
                f"{s['name']} (backfill_limit {s['backfill_limit']} needs "
                f"max_active_runs {s['backfill_limit'] + 1}, has "
                f"{s['max_active_runs']}: "
                f"{max(s['max_active_runs'] - 1, 0)} tick(s) can fire)"
                for s in inert
            ),
            hint="A backfilled tick is refused by max_active_runs exactly "
            "like an on-time one, and the currently-due tick already occupies "
            "one slot, so the rest are recorded as `max_active_runs` skips. "
            "Fires go newest-first, so the ticks lost are the oldest. Raise "
            "max_active_runs to backfill_limit + 1, or lower backfill_limit",
        )
    return _result(
        "backfill",
        CheckStatus.PASS,
        "every enabled schedule's backfill_limit fits its max_active_runs",
    )


@doctor_check(CATEGORY, "backfill", order=100)
def check_backfill(ctx: DoctorContext) -> list[CheckResult]:
    """A schedule whose own concurrency cap swallows its backfill allowance.

    A backfilled tick fires through the SAME path an on-time one does, so
    max_active_runs refuses it identically, and the currently-due tick has
    already taken a slot -- landing N backfilled ticks needs
    max_active_runs of N + 1. At the default cap of 1, ANY backfill_limit
    catches up on nothing. `hyper jobs schedules add` warns at creation, but a
    schedule created through the web admin or ``AdminAPI.create_schedule`` is
    never told. Disabled schedules are excluded: one that is not firing is not
    misconfigured yet.
    """
    return _answer(ctx, "backfill")


# =========================================================================
# unclaimable
# =========================================================================

# Jobs that are queued, runnable, and that NO live worker on their queue could
# ever claim -- above every live ceiling, wanting a capability nobody
# advertises, or pinned to an app version nobody runs. WARN and never FAIL:
# this is a workload problem, not a platform fault. The database is healthy,
# the fleet is healthy, and what is wrong is the relationship between what a
# job asks for and what the running workers accept -- which no platform
# repair fixes, and which is nobody's 3am page (the exit code is). It is also
# the one condition here that is genuinely SILENT: a backlog grows, a crash
# lands in the dead letters, a dead worker stops heartbeating, but this just sits.
DOCTOR_UNCLAIMABLE_REMEDY: Final = (
    "they are runnable and INVISIBLE to every live worker on their queue, so "
    "nothing ever claims them: they stay queued forever, never fail, and "
    "never reach the dead letters. Raise the fleet's ceiling (hyper jobs worker --priority-ceiling N), start "
    "a worker advertising the capability (hyper jobs worker --queue Q --capabilities C), start a "
    "worker on the app version the job wants (hyper jobs worker --queue Q --app-version V), "
    "or change the job (hyper jobs jobs set-priority ID N, hyper jobs jobs "
    "set-app-version ID [V|--clear]). Remember lower priority = more "
    "urgent. `hyper jobs jobs why ID` explains any one of them in full"
)

#: How many (queue, cause) groups the WARN spells out before summarising.
#: Same reasoning as DOCTOR_THREADS_NAMED: enough to see whether it is one
#: queue or the whole install, short enough to stay one report line.
DOCTOR_UNCLAIMABLE_NAMED: Final = 3


def _prio_span(lowest: int, highest: int) -> str:
    return f"priority {lowest}" if lowest == highest else f"priority {lowest}-{highest}"


def unclaimable_summary(records: list[dict[str, Any]]) -> str:
    """Name the unclaimable work, per queue and cause, for the WARN message.

    One clause per record from ``AdminAPI.unclaimable_jobs`` (whose row type
    this takes as the API returns it), each carrying the queue, the cause, the
    numbers the remedy needs, and example ids to hand to `hyper jobs jobs why`.
    One branch per cause, because each cause's numbers are different -- a
    priority span, the missing capabilities, the missing app versions -- and a
    generic clause would print the label without the fact the operator acts
    on.
    """
    clauses = []
    for r in records[:DOCTOR_UNCLAIMABLE_NAMED]:
        count = f"{r['count']}{'+' if r['count_capped'] else ''}"
        ids = ", ".join(str(i) for i in r["sample_job_ids"])
        d = r["details"]
        if r["reason"] == "above_worker_ceiling":
            clauses.append(
                f"{count} on {r['queue']!r} above every live worker's ceiling "
                f"({_prio_span(d['lowest_blocked_prio'], d['highest_blocked_prio'])}; "
                f"the highest --priority-ceiling among {r['workers_live']} live "
                f"worker(s) is {d['live_priority_ceiling']}; e.g. jobs {ids})"
            )
        elif r["reason"] == "app_version_unmet":
            missing = ", ".join(repr(v) for v in d["missing_app_versions"])
            advertised = ", ".join(d["advertised_app_versions"]) or "nothing"
            clauses.append(
                f"{count} on {r['queue']!r} needing app version {missing}, "
                f"which none of the {r['workers_live']} live worker(s) "
                f"advertises (they advertise: {advertised}; e.g. jobs {ids})"
            )
        else:
            missing = ", ".join(repr(c) for c in d["missing_capabilities"])
            advertised = ", ".join(d["advertised_capabilities"]) or "nothing"
            clauses.append(
                f"{count} on {r['queue']!r} needing capability {missing}, "
                f"which none of the {r['workers_live']} live worker(s) "
                f"advertises (they advertise: {advertised}; e.g. jobs {ids})"
            )
    named = "; ".join(clauses)
    if len(records) > DOCTOR_UNCLAIMABLE_NAMED:
        named += f"; and {len(records) - DOCTOR_UNCLAIMABLE_NAMED} more"
    return named


async def _read_unclaimable(run: _Run) -> CheckResult:
    records = await run.api().unclaimable_jobs()
    if not records:
        return _result(
            "unclaimable",
            CheckStatus.PASS,
            "no queued job is invisible to its queue's live workers",
        )
    total = sum(r["count"] for r in records)
    capped = any(r["count_capped"] for r in records)
    return _result(
        "unclaimable",
        CheckStatus.WARN,
        f"{total}{'+' if capped else ''} claimable job(s) that no live worker "
        f"can claim: {unclaimable_summary(records)}",
        hint=DOCTOR_UNCLAIMABLE_REMEDY,
    )


@doctor_check(CATEGORY, "unclaimable", order=110)
def check_unclaimable(ctx: DoctorContext) -> list[CheckResult]:
    """Work no live worker on its queue could ever claim.

    After the backlog because the backlog is what it hides inside: those jobs
    are counted in its depth, and depth alone reads as "the fleet is behind"
    when the fleet cannot see them at all. The proactive counterpart to
    `hyper jobs jobs why ID`. The query, and which cause a job gets (including
    why a queue with no live workers at all is the workers check's business,
    not this one's), are ``AdminAPI.unclaimable_jobs``'s.
    """
    return _answer(ctx, "unclaimable")


# =========================================================================
# blocked_waiters, mailbox, dead_letters, schedules
# =========================================================================


async def _read_blocked_waiters(run: _Run) -> CheckResult:
    # Bounded by the waiting set via the partial waitfor indexes and
    # jorb_dag_waiting_idx, never by the table. A DAG run's job waits on its
    # upstream EDGES (jorb_dependency), never on waitfor_*: its run's gate
    # flags it upstream_failed when its trigger rule cannot be met because an
    # upstream dead-lettered or was cancelled.
    blocked = await run.database.query_val("""
        SELECT COUNT(*) FROM jorb w
        WHERE w.state = 'waiting'
          AND ((w.waitfor_job IS NOT NULL AND EXISTS (
                    SELECT 1 FROM jorb u
                    WHERE u.id = w.waitfor_job
                      AND u.state IN ('dead_lettered', 'cancelled')))
            OR (w.waitfor_group IS NOT NULL AND EXISTS (
                    SELECT 1 FROM jorb g
                    WHERE g.run_group = w.waitfor_group
                      AND g.state IN ('dead_lettered', 'cancelled')))
            OR (w.dag_id IS NOT NULL AND w.upstream_failed))
    """)
    if blocked:
        return _result(
            "blocked_waiters",
            CheckStatus.WARN,
            f"{blocked} waiting job(s) blocked on a dead-lettered/cancelled upstream",
            hint="Retry the upstream (hyper jobs dead-letters retry) or cancel the waiter "
            "(hyper jobs jobs cancel).",
        )
    return _result(
        "blocked_waiters",
        CheckStatus.PASS,
        "no waiting jobs blocked on failed upstreams",
    )


@doctor_check(CATEGORY, "blocked_waiters", order=120)
def check_blocked_waiters(ctx: DoctorContext) -> list[CheckResult]:
    """Waiters parked on failed upstreams.

    The monitor deliberately leaves these alone -- a dead-lettered upstream is
    retryable (dead_lettered IS the dead-letter state), so only the operator knows whether it will
    be revived -- which makes this check the ONLY place the condition is
    visible.
    """
    return _answer(ctx, "blocked_waiters")


async def _read_dag_runs(run: _Run) -> CheckResult:
    # The two gates the monitor's sweep_dag_runs opens when no edge did, as
    # the sweep finds them: a queued run whose DAG has room under its
    # max_active_runs, and an admitted run's waiting node its gate would act
    # on (jorb_dag_node_verdict) -- ready while the run has max_active_jobs
    # room, or one to skip, park, expand, collect or mirror a child run onto.
    # Either one standing is a gate nothing is opening -- the monitor is not
    # running here.
    stalled = await run.database.query_one(f"""
        SELECT
          (SELECT count(*) FROM jorb_dag r
             JOIN jorb_dag_definition d ON d.id = r.definition_id
            WHERE r.state = 'queued'
              AND (d.max_active_runs IS NULL
                   OR d.max_active_runs > (
                       SELECT count(*) FROM jorb_dag x
                        WHERE x.definition_id = d.id AND x.state = 'running'))
          ) AS unadmitted,
          (SELECT count(*) FROM jorb_dag_node_verdict v
             JOIN jorb_dag r ON r.id = v.dag_id
            WHERE r.state <> 'queued'
              AND r.timed_out_at IS NULL
              AND ({SETTLEABLE_VERDICT_SQL}
                   OR (v.verdict = 'ready'
                       AND (r.max_active_jobs IS NULL
                            OR r.max_active_jobs > (
                                SELECT count(*) FROM jorb a
                                 WHERE a.dag_id = r.id
                                   AND a.state IN ('queued', 'claimed', 'running')))))
          ) AS unreleased
    """)
    unadmitted = int(stalled["unadmitted"])
    unreleased = int(stalled["unreleased"])
    if unadmitted or unreleased:
        return _result(
            "dag_runs",
            CheckStatus.WARN,
            f"{unadmitted} queued DAG run(s) their DAG has room for, "
            f"{unreleased} waiting DAG job(s) their run's gate has not acted on",
            hint="The monitor's dag runs sweep opens these each cycle: if they "
            "stand, no monitor is running here (hyper jobs monitor, or an "
            "installed queue's housekeeping thread).",
        )
    return _result(
        "dag_runs",
        CheckStatus.PASS,
        "every DAG run gate that can open is open",
    )


@doctor_check(CATEGORY, "dag_runs", order=125)
def check_dag_runs(ctx: DoctorContext) -> list[CheckResult]:
    """DAG runs held by a gate that should be open.

    A queued run is admitted when a run of its DAG stops running, and a
    waiting job is released when its last upstream finishes, each by a
    trigger in the transaction that made the room; the monitor's sweep is the
    level trigger behind them. A gate that stays shut past a monitor cycle
    means that sweep is not running.
    """
    return _answer(ctx, "dag_runs")


#: How long past its moment a parked wait or an engine deadline may stand
#: before the doctor calls it stuck: several monitor cycles, so a busy cycle
#: is not a finding.
DOCTOR_OVERDUE: Final = "interval '5 minutes'"


async def _read_parked_waits(run: _Run) -> CheckResult:
    # Both arms walk the parked rows only (jorb_parked_due_idx): a wait whose
    # timeout passed, and a wait already answered that no writer woke. The
    # monitor's sweep_parked_waits queues both every cycle; either standing
    # past it means no monitor runs here.
    stuck = await run.database.query_one(f"""
        SELECT
          (SELECT count(*) FROM jorb w
            WHERE w.state = 'waiting' AND w.wake_on IS NOT NULL
              AND w.wake_at < now() - {DOCTOR_OVERDUE}) AS overdue,
          (SELECT count(*) FROM jorb w
            WHERE w.state = 'waiting' AND w.wake_on IS NOT NULL
              AND w.updated_at < now() - {DOCTOR_OVERDUE}
              AND {WAIT_ANSWERED_SQL}) AS unwoken,
          (SELECT count(*) FROM jorb w
            WHERE w.state = 'waiting' AND w.wake_on IS NOT NULL) AS parked
    """)
    overdue = int(stuck["overdue"])
    unwoken = int(stuck["unwoken"])
    parked = int(stuck["parked"])
    if overdue or unwoken:
        return _result(
            "parked_waits",
            CheckStatus.WARN,
            f"{overdue} parked wait(s) past their timeout and {unwoken} already "
            "answered, none of them woken",
            hint="The monitor's parked waits sweep queues these each cycle: if they "
            "stand, no monitor is running here (hyper jobs monitor, or an installed "
            "queue's housekeeping thread).",
        )
    return _result(
        "parked_waits",
        CheckStatus.PASS,
        f"{parked} job(s) parked on a wait, none overdue",
    )


@doctor_check(CATEGORY, "parked_waits", order=126)
def check_parked_waits(ctx: DoctorContext) -> list[CheckResult]:
    """Jobs parked on a DXE wait (wait_message, wait_event, wait_jobs,
    wait_dag_run) that should have been woken: past their wait's timeout, or
    with what they wait on already there. The writer of that thing wakes a
    parked job in its own transaction and the monitor's sweep is the level
    trigger behind it; a parked wait left standing means the sweep is not
    running."""
    return _answer(ctx, "parked_waits")


#: The most DAGs the ``sla_misses`` finding names.
DOCTOR_SLA_DAGS_NAMED: Final = 10


async def _read_sla_misses(run: _Run) -> CheckResult:
    # jorb_sla_miss_created_idx: the last day's misses only, by DAG, with how
    # many of their runs are still going (an OPEN miss).
    rows = await run.database.query("""
        SELECT m.dag_name, count(*) AS misses,
               count(*) FILTER (WHERE r.state IN ('queued', 'running')) AS open
          FROM jorb_sla_miss m
          JOIN jorb_dag r ON r.id = m.dag_id
         WHERE m.created_at > now() - interval '1 day'
         GROUP BY m.dag_name
         ORDER BY count(*) DESC, m.dag_name
    """)
    if not rows:
        return _result("sla_misses", CheckStatus.PASS, "no SLA missed in the last day")
    total = sum(int(r["misses"]) for r in rows)
    still_open = sum(int(r["open"]) for r in rows)
    named = "; ".join(
        f"{r['dag_name']} ({r['misses']}, {r['open']} open)"
        for r in rows[:DOCTOR_SLA_DAGS_NAMED]
    )
    return _result(
        "sla_misses",
        CheckStatus.WARN,
        f"{total} SLA miss(es) in the last day, {still_open} of runs still going: "
        f"{named}",
        hint="Each one is listed by `hyper jobs dags sla-misses [--name DAG]`; an "
        "open miss is a run that is late now.",
    )


@doctor_check(CATEGORY, "sla_misses", order=127)
def check_sla_misses(ctx: DoctorContext) -> list[CheckResult]:
    """DAG runs and nodes that missed their SLA in the last day
    (``jorb_sla_miss``), by DAG, and how many of those runs are still going
    -- an OPEN miss is a run late right now."""
    return _answer(ctx, "sla_misses")


async def _read_run_deadlines(run: _Run) -> CheckResult:
    # idx_hyper_deadlines_due: the engine's queued deadlines past their due
    # instant, and the dead-lettered ones (handler failed for good). A deadline's due_at
    # is on the PLATFORM's clock ($2, utc_now(): what run_due fires by), not
    # the database's now() the rest of the engine's reads use.
    rows = await run.database.query_one(
        f"""
        SELECT
          (SELECT count(*) FROM hyper_deadlines
            WHERE state = 'queued' AND kind = ANY($1::text[])
              AND due_at < $2::timestamptz - {DOCTOR_OVERDUE}) AS overdue,
          (SELECT count(*) FROM hyper_deadlines
            WHERE state = 'dead_lettered' AND kind = ANY($1::text[])) AS dead_lettered
        """,
        registered_kinds(db.DEADLINE_RUNNER),
        utc_now(),
    )
    overdue = int(rows["overdue"])
    dead_lettered = int(rows["dead_lettered"])
    if overdue or dead_lettered:
        return _result(
            "run_deadlines",
            CheckStatus.WARN,
            f"{overdue} SLA / run-timeout / freshness deadline(s) overdue, {dead_lettered} "
            "dead-lettered",
            hint="Overdue: nothing fires the engine's deadlines here -- the monitor "
            "(hyper jobs monitor, or an installed queue's housekeeping) runs them "
            "each cycle. Dead-lettered: `hyper deadlines dead-letters list` names the "
            "error, `hyper deadlines dead-letters retry` re-arms them.",
        )
    return _result(
        "run_deadlines",
        CheckStatus.PASS,
        "every SLA, run-timeout and freshness deadline is firing",
    )


@doctor_check(CATEGORY, "run_deadlines", order=128)
def check_run_deadlines(ctx: DoctorContext) -> list[CheckResult]:
    """The engine's deadlines on the platform's ledger -- DAG run and node
    SLAs, run timeouts, assets' freshness policies: one past its moment
    unfired means nothing runs them (the monitor does), and one whose handler
    failed for good means an SLA or a freshness policy went unjudged or a run
    was never timed out."""
    return _answer(ctx, "run_deadlines")


#: The most assets an asset finding names.
DOCTOR_ASSETS_NAMED: Final = 10


async def _read_asset_freshness(run: _Run) -> CheckResult:
    # Assets with a freshness policy (few: a declared set), each with its
    # newest materialization off jorb_asset_latest_materialized_idx, and the
    # misses of the last day off jorb_asset_freshness_miss_created_idx.
    late = await run.database.query("""
        SELECT a.key,
               coalesce((SELECT max(l.last_materialized_at) FROM jorb_asset_latest l
                          WHERE l.asset_key = a.key
                            AND l.last_materialized_at IS NOT NULL), a.created_at)
                 + make_interval(secs => a.freshness_max_lag_seconds) < now() AS late
          FROM jorb_asset a
         WHERE a.freshness_max_lag_seconds IS NOT NULL
         ORDER BY a.key
    """)
    overdue = [row["key"] for row in late if row["late"]]
    missed = await run.database.query_val(
        "SELECT count(*) FROM jorb_asset_freshness_miss "
        "WHERE created_at > now() - interval '1 day'"
    )
    if overdue or missed:
        return _result(
            "asset_freshness",
            CheckStatus.WARN,
            f"{len(overdue)} asset(s) past their freshness policy now"
            + (f" ({_named(overdue, DOCTOR_ASSETS_NAMED)})" if overdue else "")
            + f"; {missed} freshness miss(es) in the last day",
            hint="`hyper jobs assets list --unfresh` names them and `hyper jobs assets "
            "freshness` lists the misses; materialize the asset (`hyper jobs assets "
            "materialize KEY`) or find why its automation or schedule did not "
            "(OPERATIONS.md, 'An asset is stale or late').",
        )
    return _result(
        "asset_freshness",
        CheckStatus.PASS,
        f"every one of {len(late)} asset(s) with a freshness policy is fresh",
    )


@doctor_check(CATEGORY, "asset_freshness", order=129)
def check_asset_freshness(ctx: DoctorContext) -> list[CheckResult]:
    """Assets past their freshness policy's max lag right now (their newest
    materialization, of any partition, older than it), and the freshness
    misses recorded in the last day (``jorb_asset_freshness_miss``)."""
    return _answer(ctx, "asset_freshness")


async def _read_asset_checks(run: _Run) -> CheckResult:
    # The (asset, partition)s whose newest materialization a blocking check
    # holds: jorb_asset_latest, one row per partition with an event.
    rows = await run.database.query("""
        SELECT asset_key, count(*) AS held
          FROM jorb_asset_latest
         WHERE check_status = 'failed'
         GROUP BY asset_key
         ORDER BY asset_key
    """)
    if rows:
        total = sum(int(r["held"]) for r in rows)
        return _result(
            "asset_checks",
            CheckStatus.WARN,
            f"{total} materialization(s) held by a failed blocking check: "
            + _named(
                [f"{r['asset_key']} ({r['held']})" for r in rows], DOCTOR_ASSETS_NAMED
            ),
            hint="`hyper jobs assets checks KEY` shows each answer; fix the data and "
            "re-run the check (`hyper jobs dead-letters retry` on its node), or "
            "materialize the asset again (OPERATIONS.md, 'A blocking asset check "
            "failed').",
        )
    return _result(
        "asset_checks", CheckStatus.PASS, "no materialization is held by a failed check"
    )


@doctor_check(CATEGORY, "asset_checks", order=130)
def check_asset_checks(ctx: DoctorContext) -> list[CheckResult]:
    """Asset partitions whose newest materialization a BLOCKING check failed:
    its downstream is held and automation does not read it until a re-run
    check passes."""
    return _answer(ctx, "asset_checks")


async def _read_asset_automation(run: _Run) -> CheckResult:
    # Automation consumers whose cursor has not moved for five minutes while
    # an event of an asset they read is newer than it: nothing evaluates them
    # (no scheduler pass), or a pending blocking check holds them that long.
    rows = await run.database.query(f"""
        SELECT c.consumer_kind, c.consumer_name
          FROM jorb_automation_cursor c
         WHERE c.updated_at < now() - {DOCTOR_OVERDUE}
           AND EXISTS (
               SELECT 1 FROM jorb_asset_event e
                WHERE e.id > c.last_event_id
                  AND e.created_at < now() - {DOCTOR_OVERDUE}
                  AND e.asset_key IN (
                      SELECT d.upstream_key FROM jorb_asset_dependency d
                       WHERE c.consumer_kind = 'asset' AND d.asset_key = c.consumer_name
                      UNION ALL
                      SELECT unnest(f.on_update_assets) FROM jorb_dag_definition f
                       WHERE c.consumer_kind = 'dag' AND f.name = c.consumer_name))
         ORDER BY c.consumer_kind, c.consumer_name
    """)
    if rows:
        names = [f"{r['consumer_kind']} {r['consumer_name']}" for r in rows]
        return _result(
            "asset_automation",
            CheckStatus.WARN,
            f"{len(rows)} automation consumer(s) behind on their assets' events by "
            f"more than 5 minutes: {_named(names, DOCTOR_ASSETS_NAMED)}",
            hint="The scheduler pass evaluates automation (`hyper jobs scheduler`, or "
            "an installed queue's housekeeping); `hyper jobs assets show KEY` shows "
            "its decisions -- a pending blocking check upstream holds it on purpose.",
        )
    return _result(
        "asset_automation", CheckStatus.PASS, "automation is keeping up with the events"
    )


@doctor_check(CATEGORY, "asset_automation", order=131)
def check_asset_automation(ctx: DoctorContext) -> list[CheckResult]:
    """Automation consumers (assets with ``automation=``, DAGs with
    ``on_update=``) whose cursor has stood for five minutes behind an event of
    an asset they read: nothing is evaluating them."""
    return _answer(ctx, "asset_automation")


async def _read_mailbox(run: _Run) -> CheckResult:
    # The pending partial index: bounded by unread mail, never by the table.
    stale = await run.database.query_val("""
        SELECT COUNT(*) FROM jorb_mailbox
        WHERE consumed_at IS NULL
          AND created_at < now() - interval '1 day'
    """)
    if stale:
        return _result(
            "mailbox",
            CheckStatus.WARN,
            f"{stale} unread mailbox message(s) older than a day",
            hint="A sender is likely using a topic its destination never "
            "recv()s (the platform will not delete unconsumed mail of live "
            "jobs -- durable delivery is the contract).",
        )
    return _result("mailbox", CheckStatus.PASS, "no unread mail older than a day")


@doctor_check(CATEGORY, "mailbox", order=135)
def check_mailbox(ctx: DoctorContext) -> list[CheckResult]:
    """Unread durable mail older than a day.

    The mailbox is durable delivery, so the platform must NEVER delete an
    unconsumed message of a live job -- a parked machine may legitimately read
    it months later -- which makes this check the only bound there is.
    """
    return _answer(ctx, "mailbox")


async def _read_dead_letters(run: _Run) -> CheckResult:
    dead_lettered = await run.database.query_val(
        "SELECT COUNT(*) FROM jorb WHERE state = 'dead_lettered'"
    )
    if dead_lettered:
        return _result(
            "dead_letters",
            CheckStatus.WARN,
            f"{dead_lettered} dead-lettered job(s) (inspect: hyper jobs dead-letters list)",
        )
    return _result("dead_letters", CheckStatus.PASS, "no dead-lettered jobs")


@doctor_check(CATEGORY, "dead_letters", order=140)
def check_dead_letters(ctx: DoctorContext) -> list[CheckResult]:
    """Dead-lettered jobs ('dead_lettered' is the terminal dead-letter state)."""
    return _answer(ctx, "dead_letters")


#: Who fires a due schedule, for the overdue finding: the standalone
#: scheduler, or an application's embedded housekeeping thread.
SCHEDULER_HINT: Final = (
    "is a scheduler running: `hyper jobs scheduler`, or an application's "
    "<queue>.housekeeping?"
)

#: The most engine-disabled schedules the ``schedules`` finding names; the
#: count beside them is all of them.
DOCTOR_DISABLED_SCHEDULES_NAMED: Final = 10


async def _read_schedules(run: _Run) -> CheckResult:
    overdue = await run.database.query_val("""
        SELECT COUNT(*) FROM jorb_schedule
        WHERE enabled AND next_run_at < now() - interval '5 minutes'
    """)
    # disabled_reason is written only by the engine (and cleared by an
    # operator's enable or pause), so this is exactly the schedules that
    # stopped firing without anyone deciding they should.
    disabled = await run.database.query(
        """
        SELECT name, disabled_reason, count(*) OVER () AS total
          FROM jorb_schedule
         WHERE NOT enabled AND disabled_reason IS NOT NULL
         ORDER BY name
         LIMIT $1
        """,
        DOCTOR_DISABLED_SCHEDULES_NAMED,
    )
    findings: list[str] = []
    if overdue:
        findings.append(
            # Two things fire schedules: the standalone scheduler process and
            # an application's embedded housekeeping thread (readiness names
            # it <queue>.housekeeping) -- the hint names both.
            f"{overdue} enabled schedule(s) overdue by >5m ({SCHEDULER_HINT})"
        )
    if disabled:
        total = disabled[0]["total"]
        named = "; ".join(f"{r['name']}: {r['disabled_reason']}" for r in disabled)
        more = f" (and {total - len(disabled)} more)" if total > len(disabled) else ""
        findings.append(f"{total} schedule(s) disabled by the engine -- {named}{more}")
    if findings:
        return _result(
            "schedules",
            CheckStatus.WARN,
            "; ".join(findings),
            hint=(
                "A schedule the engine disabled fires nothing until an operator "
                "fixes the cause and runs `hyper jobs schedules enable NAME`, "
                "which also resets its failure counts"
                if disabled
                else ""
            ),
        )
    return _result("schedules", CheckStatus.PASS, "no overdue schedules")


@doctor_check(CATEGORY, "schedules", order=150)
def check_schedules(ctx: DoctorContext) -> list[CheckResult]:
    """Enabled schedules more than five minutes past their next run (the
    scheduler is not running, or not keeping up), and schedules the ENGINE
    disabled -- disable_after_failures reached (firings that failed, or the
    schedule's jobs dead-lettering in a row), a firing it refused, a timing
    it cannot evaluate. Either stops a schedule's work with nothing else
    saying so; an operator's own pause is not reported."""
    return _answer(ctx, "schedules")


#: The most held job classes the ``circuits`` finding names.
DOCTOR_CIRCUITS_NAMED: Final = 10


async def _read_circuits(run: _Run) -> CheckResult:
    rows = await run.database.query(db.LIST_CIRCUITS_SQL, None, False)
    held = [r for r in rows if r["holding"]]
    if not held:
        return _result(
            "circuits", CheckStatus.PASS, "no circuit is holding a job class"
        )
    named = "; ".join(
        f"{r['queue']}/{r['job_name']} ({r['state']}, {r['queued_jobs']} queued)"
        for r in held[:DOCTOR_CIRCUITS_NAMED]
    )
    more = (
        f" (and {len(held) - DOCTOR_CIRCUITS_NAMED} more)"
        if len(held) > DOCTOR_CIRCUITS_NAMED
        else ""
    )
    return _result(
        "circuits",
        CheckStatus.WARN,
        f"{len(held)} circuit(s) holding their job class: {named}{more}",
        hint="Their jobs wait, they are not lost: an open circuit is probed again "
        "after its recovery time. Fix the failing dependency, then close one by "
        "hand with `hyper jobs circuits reset QUEUE JOB_NAME` "
        "(`hyper jobs circuits list` shows each).",
    )


@doctor_check(CATEGORY, "circuits", order=160)
def check_circuits(ctx: DoctorContext) -> list[CheckResult]:
    """Circuit breakers holding a job class right now (open, or half-open
    with its probe out): the class's jobs are not claimed. WARN, naming each
    held (queue, job class) and how many of its jobs wait -- held work is not
    lost, but nothing else says it is not running."""
    return _answer(ctx, "circuits")


async def _read_housekeeping(run: _Run) -> CheckResult:
    overdue = await run.database.query_val("""
        SELECT COUNT(*) FROM jorb_schedule
        WHERE enabled AND next_run_at < now() - interval '5 minutes'
    """)
    # The firers of THIS schema: each holds the schema-scoped firer key
    # (jobs.db.FirerPresence). pg_stat_activity has no schema -- counted by
    # application_name it answered for every schema of the database.
    firing = await run.database.query_val(db.FIRERS_SQL, db.FIRER_LOCK_KEY)
    if overdue and not firing:
        return _result(
            "housekeeping",
            CheckStatus.WARN,
            f"{overdue} enabled schedule(s) overdue by >5m and nothing is "
            "firing this schema's schedules (no scheduler, no embedded "
            "housekeeping)",
            hint="Run `hyper jobs scheduler` on this schema's database URL, or "
            "give an application's JobQueue its housekeeping "
            "(scheduler_interval_seconds, the default) and install it. Each "
            "marks the schema it fires while it runs (an advisory lock on "
            f"{db.FIRER_LOCK_KEY!r}, scoped to the schema), which is what "
            "this check counts.",
        )
    return _result(
        "housekeeping",
        CheckStatus.PASS,
        f"{firing} scheduler(s) firing this schema's schedules"
        + (f"; {overdue} schedule(s) overdue (see jobs/schedules)" if overdue else ""),
    )


@doctor_check(CATEGORY, "housekeeping", order=170)
def check_housekeeping(ctx: DoctorContext) -> list[CheckResult]:
    """Is anything there to fire this schema's schedules? WARN when
    enabled schedules are more than five minutes overdue AND neither the
    standalone scheduler (``hyper jobs scheduler``) nor an application's
    embedded housekeeping is running on the schema: nothing will ever fire
    them. A running firer holds the schema-scoped firer lock
    (``pg_locks``, ``jobs.db.FIRER_LOCK_KEY``), so another schema's
    scheduler in the same database does not count."""
    return _answer(ctx, "housekeeping")


#: Every check's read, by check name. ``database`` and ``config`` have none:
#: the first is the connection itself, the second reads no database.
_READS: Final[tuple[_Read, ...]] = (
    _Read("schema", _read_schema, needs_schema=True),
    _Read("triggers", _read_triggers, needs_schema=True),
    _Read("notify_queue", _read_notify_queue),
    _Read("workers", _read_workers, needs_config=True),
    _Read("job_threads", _read_job_threads, needs_config=True),
    _Read("queues", _read_queues),
    _Read("lane_limits", _read_lane_limits),
    _Read("backfill", _read_backfill),
    _Read("unclaimable", _read_unclaimable, needs_config=True),
    _Read("blocked_waiters", _read_blocked_waiters),
    _Read("dag_runs", _read_dag_runs),
    _Read("parked_waits", _read_parked_waits),
    _Read("sla_misses", _read_sla_misses),
    _Read("run_deadlines", _read_run_deadlines),
    _Read("asset_freshness", _read_asset_freshness),
    _Read("asset_checks", _read_asset_checks),
    _Read("asset_automation", _read_asset_automation),
    _Read("mailbox", _read_mailbox),
    _Read("dead_letters", _read_dead_letters),
    _Read("schedules", _read_schedules),
    _Read("circuits", _read_circuits),
    _Read("housekeeping", _read_housekeeping),
)


__all__ = [
    "CATEGORY",
    "DOCTOR_ASSETS_NAMED",
    "DOCTOR_CIRCUITS_NAMED",
    "DEFAULT_MAX_AGE_SECONDS",
    "DEFAULT_MAX_DEPTH",
    "DOCTOR_MISSING_NAMED",
    "DOCTOR_NOTIFY_FAIL",
    "DOCTOR_NOTIFY_REMEDY",
    "DOCTOR_NOTIFY_WARN",
    "DOCTOR_THREADS_NAMED",
    "DOCTOR_THREADS_REMEDY",
    "DOCTOR_UNCLAIMABLE_NAMED",
    "DOCTOR_UNCLAIMABLE_REMEDY",
    "DoctorOptions",
    "QueueBacklog",
    "StuckWorker",
    "notify_queue_verdict",
    "run_database_url",
    "run_scoped",
    "schema_drift_summary",
    "stuck_worker_summary",
    "unclaimable_summary",
]
