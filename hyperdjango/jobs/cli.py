"""``hyper jobs <verb>``: the operator's command line over a running
installation (``hyper jobs --help`` lists every verb).

MOST OF IT IS A THIN SHELL OVER ``AdminAPI``. Every verb that reads or
changes jobs, queues, workers, schedules and DAGs opens its connection
through ``get_api``, which is the only place an ``AdminAPI`` is constructed
here -- so no command can be built without this deployment's ``priority_ceiling``
and ``liveness_grace_seconds``, and none of them can answer a question
differently from the web admin, which calls the same methods. That is the
"clean separation" this file used to merely claim: the CLI owns argument
parsing, output formatting and exit codes, and owns no semantics.

The commands are the platform's (:mod:`hyperdjango.commands`), under the
``jobs`` group (:mod:`hyperdjango.jobs.commandline`), which declares the
``-c/--config`` and ``--database`` options every one of them takes and
answers a missing schema for all of them.

``doctor`` IS NOT HERE. The health checks are the platform doctor's
``jobs`` category (:mod:`hyperdjango.jobs.doctor`, registered through the
``hyperdjango.doctor`` entry point), and ``hyper jobs doctor`` is
``hyper doctor --category jobs`` run with this invocation's ``--config``,
``--database`` and backlog thresholds: one implementation of each check,
the platform's report and formats.
"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal

from hyperdjango import graphorder
from hyperdjango.audit import CLI_ACTOR
from hyperdjango.cliflags import confirm_destructive
from hyperdjango.clock import utc_now
from hyperdjango.commands import (
    Argument,
    JsonFlag,
    Option,
    YesFlag,
    command,
    command_group,
    echo,
    echo_json,
    json_text,
)
from hyperdjango.conf import NONE_LITERAL
from hyperdjango.database import Database
from hyperdjango.db import DatabaseError
from hyperdjango.graphorder import GraphCycle
from hyperdjango.limits import PageLimit, PageOffset, max_limit
from hyperdjango.lockwait import DdlLockTimeout
from hyperdjango.migrations import SchemaRepairRefused
from hyperdjango.schema_setup import SchemaSetupFailed
from hyperdjango.tenantref import TenantKind, TenantRef

# Terminal output is the platform's (hyperdjango.termout), which every
# command's listings share.
from hyperdjango.termout import (
    Colors,
    ConfigProblem,
    DatabaseProblem,
    fail,
    print_error,
    print_success,
    print_table,
    print_warning,
)
from hyperdjango.timedeltas import naturaldelta
from hyperdjango.types import JSONValue
from hyperdjango.units import format_byte_size
from hyperdjango.urlsafe import redact_url_password, redact_urls_in_text

from . import db, schema
from .admin_api import (
    PURGE_QUEUE_STATES,
    UNSET,
    AdminAPI,
    CircuitNotFound,
    ScheduleNotFound,
    Unset,
)
from .commandline import GROUP, JobsOptions
from .config import (
    DEFAULT_MAX_AGE_SECONDS,
    DEFAULT_MAX_DEPTH,
    ConfigError,
    JobsConfig,
    load_deployment_config,
)
from .dags import DagRun, DagRunJob
from .db import DagRunState, JobState
from .enqueue_rules import (
    DEFAULT_PRIORITY,
    DEFAULT_PRIORITY_CEILING,
    TagValue,
    validate_priority,
    validate_tags,
)
from .lifecycle import HISTORY_EDIT_EVENTS, TERMINAL_STATES
from .schedule_spec import ScheduleSpec
from .scheduler import schedule_tenant, schedule_timing_label
from .timing import ScheduleResult, seconds_text

# Lazy: every `hyper jobs ...` start imports this module to register its
# commands, and the doctor (the platform's whole check registry) is only
# `hyper jobs doctor`'s; a worker or monitor start must not pay for it.
lazy from .doctor import DoctorOptions, run_scoped

# The job verbs' outcomes and refusals, and how a recorded actor reads in
# `jobs history`: loaded by the verbs that act or read the history.
lazy from .operating import (
    CancelOutcome,
    DeleteOutcome,
    JobNotFound,
    ManyOutcome,
    OperatingRefused,
    RequeueOutcome,
    actor_text,
    many,
)

# What `schedules add --args` binds positions with: the class a worker would
# resolve (the deployment's [worker] jobs) and the schedule's one binding.
lazy from .pj import JobClassRefused, JobClassResolver, JobPackageImportFailed
lazy from .queue import named_arguments

#: Why the operator acted, recorded in the jobs' history beside who acted
#: (every verb that moves a job takes it).
Reason = Annotated[
    str | None, Option("Why: kept in the jobs' history beside who acted")
]

#: SQLSTATE insufficient_privilege: `db setup` names it as the role's
#: missing CREATE rather than as a failed install.
INSUFFICIENT_PRIVILEGE = "42501"


def report_outcome(outcome: CancelOutcome | RequeueOutcome | DeleteOutcome) -> None:
    """One job verb's outcome, said truthfully: a cancel REQUESTED of a
    running job is not a cancelled job (the worker stops it at its next
    await point, and a job whose worker has died stays running with only the
    request recorded)."""
    if isinstance(outcome, CancelOutcome):
        if outcome.cancel_requested:
            print_warning(
                f"Job {outcome.job_id}: cancellation requested ({outcome.state.value}"
                " -- the worker stops it at its next await point)"
            )
        else:
            print_success(f"Job {outcome.job_id} cancelled")
    elif isinstance(outcome, RequeueOutcome):
        mode = "fresh restart" if outcome.fresh else "checkpoints kept"
        print_success(f"Job {outcome.job_id} requeued ({outcome.state.value}, {mode})")
    else:
        print_success(f"Job {outcome.job_id} deleted (was {outcome.state.value})")


def report_many(outcome: ManyOutcome, output_json: bool) -> None:
    """A job verb over one id or many: each outcome and each refusal (no
    such job, a state the verb will not touch, named), or the outcome as
    JSON; exits 1 when any id was refused, after every id is reported."""
    if output_json:
        echo_json(outcome.to_json())
    else:
        for each in outcome.outcomes:
            report_outcome(each)
        for _job_id, detail in outcome.refused:
            print_error(detail)
        if len(outcome.outcomes) + len(outcome.refused) > 1:
            echo(f"\n{Colors.BOLD}Summary:{Colors.ENDC}")
            print_success(f"  Done: {len(outcome.outcomes)}")
            if outcome.refused:
                print_error(f"  Refused: {len(outcome.refused)}")
    if outcome.refused:
        raise SystemExit(1)


def parse_tags(pairs: tuple[str, ...]) -> dict[str, TagValue] | None:
    """Turn repeated `--tag key=value` arguments into a tags filter.

    Values go through JSON first so a tag stored as a number or a boolean is
    reachable from a shell (`--tag batch=7` finds 7, not "7"; `--tag
    ratio=0.5` the float), and anything JSON does not recognise stays the
    plain string it looked like (`--tag region=us-east-1`). A value that must
    be the *string* "7" is written the way JSON writes it: `--tag 'batch="7"'`.
    A tag matches its own type only, so `--tag batch=7.0` (a float) does not
    find a job tagged with the integer 7.

    Every malformed form exits non-zero via fail(): a filter the operator
    mistyped must not quietly widen to "all jobs" and report success. A
    filter no stored tag could match (validate_tags refuses it at enqueue)
    is refused the same way.
    """
    if not pairs:
        return None

    tags: dict[str, Any] = {}
    for pair in pairs:
        key, sep, raw = pair.partition("=")
        if not sep or not key:
            fail(
                f"Malformed --tag {pair!r}: expected key=value",
                "Examples: --tag customer=acme --tag region=us-east-1 --tag batch=7",
                code=2,
            )
        try:
            value: Any = json.loads(raw)
        except ValueError:
            value = raw  # a bare word, which is the common case
        if isinstance(value, dict | list):
            fail(
                f"Malformed --tag {pair!r}: tag values must be a string, "
                "number, boolean or null, not an object or an array",
                code=2,
            )
        tags[key] = value
    try:
        return validate_tags(tags)
    except ValueError as refused:
        fail(f"Malformed --tag: {refused}", code=2)


def validate_state(state: str | None) -> str | None:
    """Reject unknown job states before they reach the database's state CHECK."""
    if state is None:
        return None
    valid = [s.value for s in JobState]
    if state not in valid:
        fail(
            f"Unknown job state: {state!r}",
            f"Valid states: {', '.join(valid)}",
            code=2,
        )
    return state


#: The job a verb acts on, and the jobs a bulk verb acts on (one or more).
JobId = Annotated[int, Argument("The job's id")]
JobIds = Annotated[tuple[int, ...], Argument("One or more job ids")]

#: The queue a queue verb acts on, and the ``-q/--queue`` filter of the
#: reading verbs.
QueueName = Annotated[str, Argument("The queue's name")]
QueueFilter = Annotated[str | None, Option("Filter by queue", short="q")]

#: The DAG a dag verb acts on.
DagId = Annotated[int, Argument("The DAG's id")]

#: The schedule a schedule verb acts on: its name, which is its identity on
#: every surface (the numeric id is internal).
ScheduleName = Annotated[str, Argument("The schedule's name")]

#: ``--priority-ceiling``, declared once for every verb that writes a priority
#: (``schedules add``, ``jobs set-priority``, ``jobs fork``).
#:
#: Its default is None rather than the platform ceiling so that "not given"
#: stays distinguishable from "given as 1000": without the flag the
#: configuration's ``priority_ceiling`` decides (JOBS_PRIORITY_CEILING, else the
#: file), and a fleet that declared its real ceiling there does not have to
#: repeat it on every command line.
PriorityCeiling = Annotated[
    int | None,
    Option(
        f"The priority ceiling this fleet's workers run with (`hyper jobs "
        f"worker --priority-ceiling`, default {DEFAULT_PRIORITY_CEILING}); overrides "
        f"JOBS_PRIORITY_CEILING and the config file's priority_ceiling. A "
        f"priority above it is refused: no worker would ever claim the job."
    ),
]

#: ``--since-hours``: the look-back window of the stats verbs. A sign typo is
#: a usage error, not a window that silently looks into the future.
SinceHours = Annotated[int, Option("Hours of history to include", ge=1)]


async def open_cli_database(options: JobsOptions) -> Database:
    """The platform Database this invocation runs on; the caller disconnects it.

    The database is the jobs database (``JobsOptions.jobs_database_url``):
    ``--database``, else the ``JOB_ENGINE_DATABASE_URL`` setting, else the
    platform's (the settings tiers,
    HYPER_DATABASE_URL, DATABASE_URL, the PG* set), with the file's
    ``[db_params]`` merged in. A config file that cannot be used (a
    ``[db_params]`` key the driver cannot honour among them) is refused by
    name first (see ``deployment_config``).

    Config problems and connection problems are reported distinctly: a
    retired config key is not a database failure, and telling an operator
    otherwise sends them debugging the wrong system. Neither message prints
    the password the URL may carry.
    """
    url = options.jobs_database_url(deployment_config(options))
    if not url:
        fail(
            "No database configured",
            db.NO_JOBS_DATABASE_HINT,
            problem=ConfigProblem,
        )
    try:
        return await db.open_database(url, min_size=1)
    # blind-except: any failure to reach the database (refused, unresolvable host, malformed URL, authentication) is reported as the operator-facing connection problem with its exit code, never a traceback.
    except Exception as e:
        fail(
            f"Failed to connect to the database at {redact_url_password(url)}: "
            f"{redact_urls_in_text(str(e))}",
            problem=DatabaseProblem,
        )


async def get_api(
    options: JobsOptions, priority_ceiling: int | None = None
) -> tuple[Database, AdminAPI]:
    """The Database and the AdminAPI on it, built the one way; the caller
    disconnects the Database.

    Every verb that reaches the admin API opens its database through here
    so the API is never constructed without this deployment's priority
    ceiling -- which is what the old admin CLI used to do, leaving
    `--priority-ceiling` on `schedules add` as the only surface that knew the fleet's
    real number.

    ``priority_ceiling`` is an explicit override (a `--priority-ceiling` flag); without
    one the configuration's declaration applies.
    """
    # The deployment facts first: a config that fails the command does so
    # before a connection exists to be left open.
    config = deployment_config(options)
    if priority_ceiling is None:
        priority_ceiling = config.priority_ceiling
    database = await open_cli_database(options)
    # Same argument as the ceiling: the API is never constructed without this
    # deployment's liveness grace, so `hyper jobs workers` cannot call a
    # worker dead that the monitor considers alive. (The doctor's checks build
    # theirs the same way, from the same configuration: hyperdjango.jobs.doctor.)
    return database, AdminAPI(
        database,
        priority_ceiling=priority_ceiling,
        liveness_grace_seconds=config.liveness_grace_seconds,
    )


def deployment_config(options: JobsOptions) -> JobsConfig:
    """This deployment's configuration; a config that cannot be used fails
    the command, by name.

    The configuration is the deployment's declaration of its fleet's numbers
    (priority_ceiling, liveness_grace_seconds): ``JOBS_*`` variables over the
    file over the defaults. A file the operator NAMED, or one sitting at the
    default path, is part of that declaration; one that cannot be used is
    refused before the command does anything -- as the worker, the monitor
    and the scheduler refuse it. Running on the defaults instead refused
    priorities the fleet claims, or judged liveness by a number the monitor
    is not using, and blamed something else. Only an absent DEFAULT path
    means "no config file". Raises ConfigProblem; the doctor's
    ``jobs/config`` check reports the same refusal, worded by the same
    ``load_deployment_config``.

    A file carrying a retired key is reported as itself: a ``[web_listen]``
    table is a file that LOOKS like it configures a listener, and a command
    that quietly ignored it would leave its operator believing one runs.
    """
    try:
        return load_deployment_config(options.config_path, named=options.config_named)
    except ConfigError as e:
        # The sentence is the config module's (a retired key as itself, a
        # file named, the environment alone not naming a file nobody has),
        # shared with the doctor's jobs/config check.
        fail(str(e), problem=ConfigProblem)


# =========================================================================
# Job Management Commands
# =========================================================================


command_group(f"{GROUP} jobs", help="Manage jobs")


@command(name=f"{GROUP} jobs list")
async def jobs_list(
    options: JobsOptions,
    queue: Annotated[str | None, Option("Filter by queue", short="q")] = None,
    state: Annotated[
        str | None, Option("Filter by state (queued, running, etc.)", short="s")
    ] = None,
    job_name: Annotated[
        str | None, Option("Filter by job class (supports patterns)")
    ] = None,
    uid: Annotated[int | None, Option("Filter by user ID")] = None,
    owner: Annotated[
        str | None,
        Option(
            "Filter by owner: whose pending work the job is (enqueue's owner=, "
            "the key of the queue's per-owner pending limit), exact match"
        ),
    ] = None,
    idempotency_key: Annotated[
        str | None,
        Option(
            "Filter by at-most-once idempotency key (exact match). At most one job "
            "can hold a key, in any state, so this answers 'did this work ever "
            "run, and what became of it' — until retention reaps the row.",
        ),
    ] = None,
    tag_pairs: Annotated[
        tuple[str, ...],
        Option(
            "KEY=VALUE: filter by a job tag; repeat for AND. Matches jobs "
            "CONTAINING the pair, so extra tags on the job are fine. Values are "
            "read as JSON when they look like it (batch=7 matches the number 7; "
            "write batch='\"7\"' for the string).",
            name="tag",
        ),
    ] = (),
    limit: Annotated[PageLimit, Option("Max results", short="l")] = 50,
    offset: Annotated[PageOffset, Option("Offset for pagination", short="o")] = 0,
    output_json: JsonFlag = False,
) -> None:
    """List jobs with optional filtering"""

    validate_state(state)
    # Parsed BEFORE connecting: a mistyped filter is the operator's
    # problem, and reporting it should not depend on the database being
    # reachable.
    tags = parse_tags(tag_pairs)
    database, api = await get_api(options)
    try:
        jobs = await api.list_jobs(
            queue=queue,
            state=state,
            job_name=job_name,
            uid=uid,
            idempotency_key=idempotency_key,
            tags=tags,
            owner=owner,
            limit=limit,
            offset=offset,
        )

        if output_json:
            echo_json(jobs)
        else:
            if not jobs:
                print_warning("No jobs found")
                return

            headers = ["ID", "State", "Queue", "Job Class", "Priority", "Created"]
            rows = []
            for job in jobs:
                created = job["created_at"][:19] if job["created_at"] else ""
                rows.append(
                    [
                        str(job["id"]),
                        job["state"],
                        job["queue"],
                        job["job_name"],
                        str(job["priority"]),
                        created,
                    ]
                )

            print_table(headers, rows)
            print_warning(
                f"\nShowing {len(jobs)} job(s). Use --limit and --offset for pagination."
            )
    finally:
        await database.disconnect()


@command(name=f"{GROUP} jobs enqueue")
async def jobs_enqueue(
    options: JobsOptions,
    job_name: Annotated[
        str,
        Argument(
            "The job's name: its @job(name=...), else the class's dotted path "
            "(what `jobs list` shows under Job Class)"
        ),
    ],
    queue: Annotated[str, Option("The queue it goes on", short="q")] = "default",
    kwargs: Annotated[
        str, Option("The task's arguments, a JSON object: '{\"user_id\": 7}'")
    ] = "{}",
    priority: Annotated[
        int, Option("Priority: LOWER is MORE urgent (refused above the ceiling)")
    ] = DEFAULT_PRIORITY,
    run_in_seconds: Annotated[
        float | None, Option("Seconds from now before it may run (default: now)")
    ] = None,
    timeout_seconds: Annotated[
        float | None,
        Option("Seconds (fractional) one attempt may run (default: the job class's)"),
    ] = None,
    owner: Annotated[
        str | None,
        Option("Whose pending work it is (counted against the per-owner limit)"),
    ] = None,
    idempotency_key: Annotated[
        str | None,
        Option(
            "At most one job ever with this key: a repeat prints the existing "
            "job's id and writes nothing"
        ),
    ] = None,
    pending_key: Annotated[
        str | None,
        Option("One queued job per key on the queue (refused while one waits)"),
    ] = None,
    lane: Annotated[
        str | None, Option("The fair-share lane on a queue with lane limits")
    ] = None,
    tag_pairs: Annotated[
        tuple[str, ...],
        Option("KEY=VALUE: a tag the job carries; repeat for several", name="tag"),
    ] = (),
    priority_ceiling: PriorityCeiling = None,
    reason: Reason = None,
    output_json: JsonFlag = False,
) -> None:
    """Enqueue one job by name and print its id: a smoke test or a hand-run

    The row is written by the client every application uses (the same
    validation, owner admission and NOTIFY), through the admin API's
    enqueue verb -- the one `POST /api/jobs` runs -- so the job's history
    names the CLI as who enqueued it (with the reason); a worker that
    resolves the name runs it.
    """

    try:
        arguments = json.loads(kwargs)
    except json.JSONDecodeError as exc:
        fail(f"--kwargs is not JSON: {exc}", code=2)
    if not isinstance(arguments, dict):
        fail("--kwargs is a JSON object of the task's arguments by name", code=2)
    tags = parse_tags(tag_pairs)
    database, api = await get_api(options, priority_ceiling=priority_ceiling)
    try:
        try:
            job_id = await api.enqueue_job(
                job_name,
                kwargs=arguments,
                queue=queue,
                priority=priority,
                run_in_seconds=run_in_seconds,
                timeout_seconds=timeout_seconds,
                owner=owner,
                idempotency_key=idempotency_key,
                pending_key=pending_key,
                lane=lane,
                tags=tags,
                actor=CLI_ACTOR,
                reason=reason,
            )
        except ValueError as exc:
            fail(str(exc))
    finally:
        await database.disconnect()
    if output_json:
        echo_json({"job_id": job_id, "queue": queue, "job_name": job_name})
    else:
        print_success(f"Enqueued job {job_id} ({job_name} on {queue})")


@command(name=f"{GROUP} jobs inspect")
async def jobs_inspect(
    options: JobsOptions, job_id: JobId, output_json: JsonFlag = False
) -> None:
    """Show detailed information about a job"""

    database, api = await get_api(options)
    try:
        job = await api.get_job(job_id)

        if not job:
            fail(f"Job {job_id} not found")

        if output_json:
            echo_json(job)
        else:
            forks = await api.list_forks(job_id)
            echo(f"\n{Colors.BOLD}Job {job_id} Details{Colors.ENDC}")
            echo("-" * 50)
            echo(f"State:           {job['state']}")
            echo(f"Queue:           {job['queue']}")
            echo(f"Job Class:       {job['job_name']}")
            echo(f"Priority:        {job['priority']}")
            echo(f"Created:         {job['created_at']}")
            echo(f"Updated:         {job['updated_at']}")
            echo(f"Run At:          {job['run_at']}")
            echo(f"Attempts:        {job['attempts']}")
            echo(f"Error Count:     {job['error_count']}")

            # Lineage, both directions. `forked_from` alone under-reports
            # it: the reference is ON DELETE SET NULL, so a fork whose
            # source has been reaped keeps only the fork origin recorded
            # on its own row (fork_from_step, fork_steps_copied) -- and
            # saying "step 4, source gone" is a better answer than saying
            # nothing.
            fork_step = job["fork_from_step"]
            if job["forked_from"] or fork_step is not None:
                source = (
                    f"job {job['forked_from']}"
                    if job["forked_from"]
                    else "a job since deleted"
                )
                detail = (
                    f" at step {fork_step} "
                    f"({job['fork_steps_copied']} checkpoint(s) copied)"
                    if fork_step is not None
                    else ""
                )
                echo(f"Forked From:     {source}{detail}")
            if forks:
                echo(f"Forked Into:     {', '.join(str(f) for f in forks)}")

            # Printed only when set, like every optional field here --
            # and worth a line of its own when it is, because it is the
            # reason a re-enqueue of this work would come straight back
            # to this job instead of creating another.
            if job["idempotency_key"]:
                echo(f"Idempotency Key: {job['idempotency_key']}")
            # Also only when set, and for the same reason as Idempotency Key
            # above: it explains why a queued job's run_at keeps
            # moving. "Fires" repeats run_at deliberately -- read
            # here it is a deadline the producers control, not a delay
            # somebody configured once.
            if job["debounce_key"]:
                echo(f"Debounce:        {job['debounce_key']}")
                # The key stays on the row as provenance -- which window
                # produced this job -- but the window itself closes at
                # the first claim, so the fire time is only news while
                # the row can still be bounced.
                if job["state"] == "queued" and job["attempts"] == 0:
                    echo(f"  fires:         {job['run_at']}")
                    cap = job["debounce_deadline_at"]
                    echo(f"  cap:           {cap or 'none (may defer indefinitely)'}")
                else:
                    echo("  window:        closed (released at the claim)")
            if job["capability"]:
                echo(f"Capability:      {job['capability']}")
            # Only when set, like every optional field here -- and worth
            # its own line, because it is the whole reason a healthy-looking
            # queued job may be claimable by nobody.
            if job["app_version"]:
                echo(f"App Version:     {job['app_version']}")
            # The fair-share lane this job counts against: on a queue with
            # lane_limits, max_active_jobs and rate_limit are counted
            # per distinct lane, so this string is what decides
            # WHICH cap holds the job back. Invisible everywhere else on a
            # per-job basis -- `queues show` names the scope but not the
            # lanes -- which left the one command whose job is to show
            # everything about a job unable to answer "why is this tenant's
            # work waiting while that tenant's runs".
            if job["lane"]:
                echo(f"Lane:            {job['lane']}")
            if job["uid"]:
                echo(f"User ID:         {job['uid']}")
            if job["tags"]:
                echo(f"Tags:            {json_text(job['tags'])}")
            if job["worker_host"]:
                echo(f"Worker:          {job['worker_host']}:{job['worker_pid']}")

            echo(f"\nArguments:")
            echo_json(job["kwargs"])

            if job["result"]:
                echo(f"\nResult:")
                echo_json(job["result"])

            if job["error_message"]:
                echo(f"\n{Colors.FAIL}Error:{Colors.ENDC}")
                echo(job["error_message"])

            if job["error_backtrace"]:
                echo(f"\n{Colors.FAIL}Backtrace:{Colors.ENDC}")
                echo(job["error_backtrace"])

    finally:
        await database.disconnect()


@command(name=f"{GROUP} jobs why")
async def jobs_why(
    options: JobsOptions, job_id: JobId, output_json: JsonFlag = False
) -> None:
    """Explain, in one command, why a job is not running

    The answer comes from the claim path itself (the `jorb_claim()` function
    every worker calls), so it covers every way a job can fail to be
    claimed — terminal, held by a worker, parked on a dependency, deferred,
    a paused queue, a concurrency cap or rate limit, no live workers on the
    queue, a capability nobody advertises, an app version nobody runs, or a
    priority above every live worker's ceiling — and says which one, with the
    numbers behind it.

    Assembling this by hand took `jobs inspect`, `queues show`, `workers
    list` and a query, and the priority-ceiling case could not be answered
    at all.
    """

    database, api = await get_api(options)
    try:
        answer = await api.explain_job(job_id)

        if not answer:
            fail(f"Job {job_id} not found")

        if output_json:
            echo_json(answer)
            return

        echo(f"\n{Colors.BOLD}Job {job_id}: {answer['reason']}{Colors.ENDC}")
        echo(
            f"{answer['state']}  {answer['queue']}  "
            f"{answer['job_name']}  priority {answer['priority']}"
            + (f"  capability {answer['capability']}" if answer["capability"] else "")
            + (
                f"  app version {answer['app_version']}"
                if answer["app_version"]
                else ""
            )
            + (
                f"  idempotency key {answer['idempotency_key']}"
                if answer["idempotency_key"]
                else ""
            )
        )
        echo("-" * 50)
        echo(answer["summary"])
        if answer["details"]:
            echo("")
            for key, value in answer["details"].items():
                shown = (
                    ", ".join(str(v) for v in value)
                    if isinstance(value, list)
                    else value
                )
                echo(f"    {key + ':':<32} {shown}")
    finally:
        await database.disconnect()


@command(name=f"{GROUP} jobs cancel")
async def jobs_cancel(
    options: JobsOptions,
    job_ids: JobIds,
    reason: Reason = None,
    output_json: JsonFlag = False,
) -> None:
    """Cancel one or more jobs.

    Queued and waiting jobs are cancelled immediately. A claimed or running
    job gets a cancellation REQUEST delivered to its worker, which stops the
    task at its next await point — reported distinctly, because a job whose
    worker has died stays running with only the request recorded. A job that
    does not exist or already has its outcome is named, and the command exits
    1 once every id is reported.
    """

    database, api = await get_api(options)
    try:
        outcome = await api.cancel_jobs(job_ids, actor=CLI_ACTOR, reason=reason)
    finally:
        await database.disconnect()
    report_many(outcome, output_json)


@command(name=f"{GROUP} jobs set-priority")
async def jobs_set_priority(
    options: JobsOptions,
    job_id: JobId,
    priority: Annotated[int, Argument("The new priority (lower is more urgent)")],
    priority_ceiling: PriorityCeiling = None,
    reason: Reason = None,
    output_json: JsonFlag = False,
) -> None:
    """Change a queued or waiting job's priority.

    Recorded in the job's history as a priority_set edit (the priority
    before and after), with the CLI as its actor and the reason.

    Lower numbers are claimed first. Only jobs still in the queue can be
    re-prioritised: once claimed, priority no longer decides anything. A
    priority above the deployment's worker ceiling is refused, because no
    worker would ever claim the job -- so a fleet running a raised ceiling
    declares it (config `priority_ceiling`, or `--priority-ceiling` here) rather than
    being locked out of the priorities its own workers accept.
    """

    database, api = await get_api(options, priority_ceiling=priority_ceiling)
    try:
        try:
            edited = await api.set_priority(
                job_id, priority, actor=CLI_ACTOR, reason=reason
            )
        except (JobNotFound, OperatingRefused) as refused:
            fail(str(refused))
        except ValueError as e:
            fail(str(e), code=2)
    finally:
        await database.disconnect()
    if output_json:
        echo_json(edited.to_json())
    else:
        print_success(f"Job {job_id} priority set to {edited.priority}")


@command(name=f"{GROUP} jobs set-app-version")
async def jobs_set_app_version(
    options: JobsOptions,
    job_id: JobId,
    version: Annotated[str | None, Argument("The app version to pin to")] = None,
    # A flag here, a 'none' string over in `queues limits` -- the divergence is
    # DELIBERATE and is spelled out so the next reader does not "fix" one to
    # match the other. An app version's value space is every string a build can
    # be called, so a sentinel value could collide with a legitimate pin and a
    # flag cannot be mistaken for one; a limit's value space is the integers,
    # which has no room for a flag, so `--max-active-jobs none` says "unset" in
    # the one place the value already had to be parsed.
    clear: Annotated[
        bool,
        Option(
            "UNPIN the job: any live worker may then claim it. The remedy for "
            "work stranded by a deploy that moved on. A flag, deliberately, where "
            "`queues limits` unsets with the string 'none': a version pin is an "
            "arbitrary string, so no sentinel VALUE could be safely reserved, "
            "while a limit is an integer with no room for a flag"
        ),
    ] = False,
    reason: Reason = None,
    output_json: JsonFlag = False,
) -> None:
    """Re-pin (or unpin) a queued or waiting job's app version.

    Recorded in the job's history as an app_version_set edit (the pin before
    and after), with the CLI as its actor and the reason.

    A job with an app_version is claimed ONLY by a worker advertising the same
    one (`hyper jobs worker --app-version`), so a job pinned to a build nobody runs sits
    queued forever -- it never fails and never reaches the dead letters. This is one of
    the two documented ways out; the other is starting a worker on the version
    the job wants. `--clear` unpins the job, which makes every live worker on
    its queue a candidate again.

    Only jobs still in the queue can be repinned: once claimed, the job has
    already been matched to a worker and the pin decides nothing. Mirrors
    `jobs set-priority`, which refuses the same states for the same reason.
    """
    if clear and version is not None:
        fail(
            "pass either a VERSION or --clear, not both: one pins the job to a "
            "build and the other removes the pin",
            code=2,
        )
    if not clear and version is None:
        fail(
            "name the app version to pin this job to, or pass --clear to "
            "unpin it (an empty pin is not the same as no pin: no worker can "
            "advertise it)",
            code=2,
        )

    database, api = await get_api(options)
    try:
        try:
            edited = await api.update_job_app_version(
                job_id, version, actor=CLI_ACTOR, reason=reason
            )
        except (JobNotFound, OperatingRefused) as refused:
            fail(str(refused))
        except ValueError as e:
            fail(str(e), code=2)
    finally:
        await database.disconnect()
    if output_json:
        echo_json(edited.to_json())
    else:
        print_success(
            f"Job {job_id} unpinned (any worker may claim it)"
            if clear
            else f"Job {job_id} pinned to app version {version}"
        )


@command(name=f"{GROUP} jobs delete", destructive=True)
async def jobs_delete(
    options: JobsOptions,
    job_ids: JobIds,
    yes: YesFlag = False,
    output_json: JsonFlag = False,
) -> None:
    """Delete one or more jobs (permanent!)

    Takes as many ids as `jobs cancel` does, and reports the
    same way: a line per id, then a summary. ONE confirmation covers the
    whole list, naming how many rows are about to go.
    """

    target = f"job {job_ids[0]}" if len(job_ids) == 1 else f"{len(job_ids)} job(s)"
    if not confirm_destructive(f"Delete {target}? This is permanent", yes=yes):
        echo("Cancelled")
        return

    database, api = await get_api(options)
    try:
        outcome = await many(job_ids, api.delete_job)
    finally:
        await database.disconnect()
    report_many(outcome, output_json)


@command(name=f"{GROUP} jobs history")
async def jobs_history(
    options: JobsOptions, job_id: JobId, output_json: JsonFlag = False
) -> None:
    """Show a job's full history: transitions (with per-attempt errors) and edits"""

    database, api = await get_api(options)
    try:
        history = await api.get_job_history(job_id)

        if output_json:
            echo_json(history)
            return

        if not history:
            print_warning(f"No history for job {job_id}")
            return

        echo(f"\n{Colors.BOLD}Job {job_id} History{Colors.ENDC}")
        headers = ["At", "Event", "From", "Epoch", "Errors", "Worker", "By", "Error"]
        rows = []
        for h in history:
            detail = h["detail"] or {}
            worker = (
                f"{detail['worker_host']}:{detail['worker_pid']}"
                if detail.get("worker_host")
                else "-"
            )
            error = detail.get("error") or ""
            if len(error) > 40:
                error = error[:37] + "..."
            # An edit of a claim gate reads as the value it changed: from -> to.
            came_from = (
                f"{detail.get('from')} -> {detail.get('to')}"
                if h["event"] in HISTORY_EDIT_EVENTS
                else str(detail.get("from") or "-")
            )
            rows.append(
                [
                    h["created_at"][:19],
                    h["event"],
                    came_from,
                    str(detail.get("run_epoch", "-")),
                    str(detail.get("error_count", "-")),
                    worker,
                    actor_text(h["actor_id"], h["actor_via"]),
                    error or detail.get("reason") or "",
                ]
            )

        print_table(headers, rows, max_width=140)
        echo(f"\nTotal: {len(history)} event(s)")

        # A fork has no event of its own -- this table records a job's
        # transitions and edits, and a fork is neither -- so its origin
        # rides on the row that IS its creation: the 'enqueued' one.
        origin = history[0]["detail"] or {}
        if "forked_from" in origin:
            echo(
                f"Forked from job {origin['forked_from']} at step "
                f"{origin.get('from_step')} "
                f"({origin.get('steps_copied')} checkpoint(s) copied)"
            )

    finally:
        await database.disconnect()


@command(name=f"{GROUP} jobs steps")
async def jobs_steps(
    options: JobsOptions, job_id: JobId, output_json: JsonFlag = False
) -> None:
    """Show a job's DXE step checkpoints"""

    database, api = await get_api(options)
    try:
        steps = await api.get_job_steps(job_id)

        if output_json:
            echo_json(steps)
            return

        if not steps:
            print_warning(f"No step checkpoints for job {job_id}")
            return

        echo(f"\n{Colors.BOLD}Job {job_id} Steps{Colors.ENDC}")
        headers = ["Seq", "Name", "Epoch", "Status", "Duration", "Error"]
        rows = []
        for s in steps:
            if s["error"]:
                status = f"{Colors.FAIL}error{Colors.ENDC}"
            elif s["finished_at"]:
                status = f"{Colors.OKGREEN}ok{Colors.ENDC}"
            else:
                status = "in-progress"

            duration = (
                f"{s['duration_seconds']:.3f}s"
                if s["duration_seconds"] is not None
                else "-"
            )
            error = s["error"] or ""
            if len(error) > 40:
                error = error[:37] + "..."

            rows.append(
                [
                    str(s["step_seq"]),
                    s["name"],
                    str(s["run_epoch"]),
                    status,
                    duration,
                    error,
                ]
            )

        print_table(headers, rows, max_width=120)
        echo(f"\nTotal: {len(steps)} step(s)")

    finally:
        await database.disconnect()


@command(name=f"{GROUP} jobs rerun")
async def jobs_rerun(
    options: JobsOptions,
    job_id: JobId,
    resume: Annotated[
        bool,
        Option(
            "Keep DXE checkpoints and durable streams: completed steps "
            "fast-forward instead of re-executing"
        ),
    ] = False,
    reason: Reason = None,
    output_json: JsonFlag = False,
) -> None:
    """RE-RUN a terminal job — including a FINISHED one (repeats side effects)

    By default the run is fresh: DXE checkpoints and durable streams are wiped
    and the job re-executes from step 1, streaming from seq 0, which is what
    "run it again" means. Pass --resume to keep both instead — completed steps
    fast-forward and execution continues where it left off, which is how an
    interrupted durable job is resumed.

    A dead-lettered job's own verb is `dead-letters retry` (one statement
    for any number, a fresh error budget, checkpoints kept). A cancelled job is
    run again here: `--resume` keeps its checkpoints.
    """

    database, api = await get_api(options)
    try:
        try:
            outcome = await api.rerun_job(
                job_id, fresh=not resume, actor=CLI_ACTOR, reason=reason
            )
        except (JobNotFound, OperatingRefused) as refused:
            fail(str(refused))
    finally:
        await database.disconnect()
    if output_json:
        echo_json(outcome.to_json())
    else:
        report_outcome(outcome)


@command(name=f"{GROUP} jobs mark")
async def jobs_mark(
    options: JobsOptions,
    job_id: JobId,
    state: Annotated[
        Literal["finished", "dead_lettered", "skipped"], Option("The outcome to set")
    ],
    result: Annotated[
        str | None, Option("A finished job's result, as JSON (default: null)")
    ] = None,
    reason: Reason = None,
    output_json: JsonFlag = False,
) -> None:
    """Set a job's outcome by hand: finished, dead_lettered or skipped

    Its dependents follow as from a worker's outcome (a DAG node's downstream
    through its run's gate, a waitfor dependent woken); no job hook runs.
    Refused while a worker holds the job (cancel it first) and for the state
    it is already in. Recorded with you as the actor.

    Examples:
        hyper jobs jobs mark 123 --state finished --reason "loaded by hand"
    """
    value = _result(result)
    database, api = await get_api(options)
    problem: str | None = None
    try:
        outcome = await api.mark_job(
            job_id, state, result=value, actor=CLI_ACTOR, reason=reason
        )
        _report_mark(outcome.to_json(), output_json)
    except (ValueError, LookupError) as e:
        problem = str(e)
    finally:
        await database.disconnect()
    if problem is not None:
        fail(problem)


#: How often ``jobs logs --follow`` asks for new lines.
FOLLOW_POLL_SECONDS = 1.0


def _echo_log_lines(lines: list[dict[str, Any]]) -> None:
    for line in lines:
        echo(f"{line['logged_at']} {line['level']:<8} {line['message']}")


@command(name=f"{GROUP} jobs logs")
async def jobs_logs(
    options: JobsOptions,
    job_id: JobId,
    attempt: Annotated[
        int | None, Option("Which attempt (default: the newest that logged)", ge=1)
    ] = None,
    follow: Annotated[
        bool,
        Option(
            "Keep printing new lines as the job writes them, until it ends "
            "(follows each new attempt)"
        ),
    ] = False,
    output_json: JsonFlag = False,
) -> None:
    """Show what a job logged in one of its attempts

    The lines the job logged through the platform logger while the attempt
    ran, written by its worker every JOB_ENGINE_LOG_FLUSH_INTERVAL_SECONDS and when
    the attempt ended. An attempt keeps its newest
    JOB_ENGINE_LOG_MAX_LINES_PER_ATTEMPT lines; the count of earlier ones dropped is
    shown first.

    Examples:
        hyper jobs jobs logs 123
        hyper jobs jobs logs 123 --attempt 2
        hyper jobs jobs logs 123 --follow
    """
    database, api = await get_api(options)
    try:
        if await api.get_job(job_id) is None:
            fail(f"Job {job_id} not found")
        page = await api.get_job_logs(job_id, attempt=attempt)
        if output_json and not follow:
            echo_json(page.to_json())
            return
        if page.attempt is None and not follow:
            print_warning(f"Job {job_id} has logged nothing")
            return
        shown = page.attempt
        if shown is not None:
            echo(f"{Colors.BOLD}Job {job_id}, attempt {shown}{Colors.ENDC}")
            if page.dropped:
                echo(f"… {page.dropped} earlier line(s) dropped")
        _echo_log_lines([line.to_json() for line in page.entries])
        # The ledger position to read from next: a page's next_after.
        after = page.next_after
        while follow:
            job = await api.get_job(job_id)
            ended = job is None or job["state"] in TERMINAL_STATES
            newest = await api.get_job_logs(job_id, attempt=attempt)
            if newest.attempt is not None and newest.attempt != shown:
                shown, after = newest.attempt, 0
                echo(f"{Colors.BOLD}Job {job_id}, attempt {shown}{Colors.ENDC}")
            if shown is not None:
                fresh = await api.get_job_logs(job_id, attempt=shown, after=after)
                _echo_log_lines([line.to_json() for line in fresh.entries])
                after = fresh.next_after
            if ended:
                return
            await asyncio.sleep(FOLLOW_POLL_SECONDS)
    finally:
        await database.disconnect()


@command(name=f"{GROUP} jobs fork")
async def jobs_fork(
    options: JobsOptions,
    job_id: JobId,
    from_step: Annotated[
        int | None,
        Option(
            "1-based step the fork EXECUTES first; steps before it are copied "
            "as checkpoints and fast-forward (default: 1, copy nothing)"
        ),
    ] = None,
    from_failure: Annotated[
        bool, Option("Start at the first step whose checkpoint recorded an error")
    ] = False,
    queue: Annotated[
        str | None, Option("Run the fork on another queue", short="q")
    ] = None,
    priority: Annotated[
        int | None, Option("Run the fork at another priority", short="p")
    ] = None,
    app_version: Annotated[
        str | None,
        Option(
            "PIN the fork to a code version (only a worker advertising it will "
            "claim the fork). The source's pin is never inherited: a fork is "
            "usually how work is re-run under NEW code, so inheriting it would "
            "strand the fork on the build you just replaced"
        ),
    ] = None,
    priority_ceiling: PriorityCeiling = None,
    reason: Reason = None,
    output_json: JsonFlag = False,
) -> None:
    """FORK a job into a NEW job that starts at a given step

    `retry` and `rerun` requeue the SAME row -- same id, same history. A
    fork creates a NEW job that re-executes this one's work from --from-step,
    with the steps before it copied in as checkpoints so they fast-forward
    instead of running again.

    The source is never touched: it may be in ANY state, running included,
    and its state, checkpoints and result are exactly as they were
    afterwards. That is what makes fork the incident verb -- deploy the fix,
    fork the dead-lettered job from the step that broke (--from-failure), and the
    completed prefix is not paid for twice.

    The fork inherits the job's class, arguments, queue, priority,
    capability, retry/timeout policy, and everything that says whose work it
    is -- uid, tags and lane, so a tenant's fork stays theirs and
    stays in their fair-share lane. It does NOT inherit identity:
    no pending_key, no idempotency_key, no debounce_key, no
    schedule, no DAG or
    dependency edges -- two live rows sharing an idempotency key would make
    that key mean nothing, and an idempotency_key promises there is only one. It
    does not inherit the source's app_version either: pass --app-version to
    pin the fork, which is how "deploy the fix, then fork" works.

    --priority is refused above the deployment's worker ceiling, exactly as
    `jobs set-priority` refuses it: no worker would claim the fork. The
    ceiling comes from the config file's `priority_ceiling`, and --priority-ceiling
    overrides it for one command.

    Streams, events and mail are the SOURCE's output and are not copied.
    """
    # Checked before the async body, like `jobs set-app-version` checks its
    # own VERSION/--clear pair: this failure is about the operator's arguments
    # and nothing else, so it must not cost a database connection (and must
    # not depend on one being reachable) to be reported.
    if from_failure and from_step is not None:
        fail(
            "--from-step and --from-failure both name where to start; pass one",
            code=2,
        )

    database, api = await get_api(options, priority_ceiling=priority_ceiling)
    try:
        try:
            if from_failure:
                result = await api.fork_job_from_failure(
                    job_id,
                    queue=queue,
                    priority=priority,
                    app_version=app_version,
                    actor=CLI_ACTOR,
                    reason=reason,
                )
            else:
                result = await api.fork_job(
                    job_id,
                    from_step=1 if from_step is None else from_step,
                    queue=queue,
                    priority=priority,
                    app_version=app_version,
                    actor=CLI_ACTOR,
                    reason=reason,
                )
        except (db.ForkRefused, JobNotFound) as refusal:
            fail(str(refusal))
        except ValueError as unclaimable:  # a priority above the ceiling
            fail(str(unclaimable), code=2)

        if output_json:
            echo_json(result.to_json())
            return
        print_success(f"Job {result.job_id} forked from job {result.source_job_id}")
        copied = result.steps_copied
        echo(
            f"  starts at step {result.from_step}"
            + (
                f" ({copied} checkpoint(s) copied, fast-forwarded)"
                if copied
                else " (no checkpoints copied: re-runs from the start)"
            )
        )
        echo(f"  queue {result.queue}  priority {result.priority}")
    finally:
        await database.disconnect()


# =========================================================================
# Queue Management Commands
# =========================================================================


command_group(f"{GROUP} queues", help="Manage queues")


def _fmt_limit(value: int | None) -> str:
    """Render an optional numeric limit ('-' means unlimited)."""
    return str(value) if value is not None else "-"


#: The scope marker a limit carries on a queue with jorb_queue.lane_limits.
#:
#: ONE string, used by every table-cell renderer that prints a limit, because
#: two surfaces printing the same number with different scope wording (or with
#: the scope on one and not the other) is how an operator learns to distrust
#: both. `queues list` and `queues stats` render it from here; `queues show`
#: has room for the longer "PER lane" and says that instead (see
#: `_echo_queue_control`).
LANE_SCOPE = " /lane"


def _fmt_scoped_limit(value: int | None, lane_limited: bool) -> str:
    """A queue limit with the "/lane" scope marker its queue earns.

    THE SUFFIX IS LOAD-BEARING. On a queue with lane_limits both limits
    are counted PER jorb.lane, so a bare "5" against a queue running
    40 jobs reads as a limit that has stopped working -- it is 5 per lane
    across eight lanes, doing exactly what it was set to do. Printed ON the
    number and not as a Lane-limited column of its own for the reason
    `_echo_queue_control` prints the scope on each limit and the web queues
    table repeats it: an operator reading one number must never have to look
    elsewhere on the row to learn which of the two things it means.

    Unlimited ('-') carries no marker: there is no cap for the lane scope to
    apply to, and "- /lane" reads as a limit that exists.
    """
    if value is None:
        return "-"
    return f"{value}{LANE_SCOPE}" if lane_limited else str(value)


@command(name=f"{GROUP} queues list")
async def queues_list(options: JobsOptions, output_json: JsonFlag = False) -> None:
    """List all queues with their pause/limit controls"""

    database, api = await get_api(options)
    try:
        queues = await api.list_queues()

        if output_json:
            echo_json(queues)
            return

        if not queues:
            print_warning("No queues found")
            return

        headers = ["Queue", "Paused", "Max Conc", "Rate Limit", "Rate Period"]
        rows = []
        for q in queues:
            # `/lane` on both limits when this queue counts them per
            # lane -- see _fmt_scoped_limit for why the scope
            # travels with the number rather than living in a column.
            lane_limited = q["lane_limits"]
            rows.append(
                [
                    q["name"],
                    "yes" if q["paused"] else "no",
                    _fmt_scoped_limit(q["max_active_jobs"], lane_limited),
                    _fmt_scoped_limit(q["rate_limit"], lane_limited),
                    f"{q['rate_period_seconds']:g}s",
                ]
            )
        print_table(headers, rows)

    finally:
        await database.disconnect()


@command(name=f"{GROUP} queues stats")
async def queues_stats(options: JobsOptions, output_json: JsonFlag = False) -> None:
    """Show statistics for every queue

    Fleet-wide by design: `queues show NAME` is the single-queue view, with
    the pause and limit controls alongside the counts.
    """

    database, api = await get_api(options)
    try:
        stats = await api.queue_stats()

        if output_json:
            echo_json(stats)
        else:
            if not stats:
                print_warning("No stats available")
                return

            # Every state Total sums gets a column, in `queues show`'s
            # order. Total counts scheduled/claimed/cancelled too, so
            # omitting them printed a row whose numbers did not add up.
            headers = [
                "Queue",
                "Paused",
                "Queued",
                "Scheduled",
                "Claimed",
                "Running",
                "Waiting",
                "Finished",
                "Dead-lettered",
                "Cancelled",
                "Total",
                "Limits",
            ]
            rows = []
            for s in stats:
                # The lane scope travels with the numbers here exactly as
                # it does in `queues list` (see _fmt_scoped_limit): this
                # row prints Running beside Limits, and "conc=5" next to
                # "Running 40" reads as a limit that has stopped working
                # when it is 5 per lane across eight lanes.
                scope = LANE_SCOPE if s["lane_limits"] else ""
                limits = []
                if s["max_active_jobs"] is not None:
                    limits.append(f"conc={s['max_active_jobs']}{scope}")
                if s["rate_limit"] is not None:
                    limits.append(
                        f"rate={s['rate_limit']}/{s['rate_period_seconds']:g}s{scope}"
                    )
                rows.append(
                    [
                        s["queue"],
                        "yes" if s["paused"] else "no",
                        str(s["queued"]),
                        str(s["scheduled"]),
                        str(s["claimed"]),
                        str(s["running"]),
                        str(s["waiting"]),
                        str(s["finished"]),
                        str(s["dead_lettered"]),
                        str(s["cancelled"]),
                        str(s["total"]),
                        ", ".join(limits) or "-",
                    ]
                )

            print_table(headers, rows, max_width=160)

            # Show oldest queued job age if available
            for s in stats:
                if s.get("backlog_oldest_age_seconds"):
                    age = int(s["backlog_oldest_age_seconds"])
                    minutes = age // 60
                    echo(
                        f"\nOldest queued job in '{s['queue']}': {minutes} minutes ago"
                    )

    finally:
        await database.disconnect()


@command(name=f"{GROUP} queues purge", destructive=True)
async def queues_purge(
    options: JobsOptions,
    queue: QueueName,
    state: Annotated[
        str | None,
        Option(
            "Purge jobs in THIS state instead of the default "
            f"({'/'.join(PURGE_QUEUE_STATES)}) -- the only way to delete live "
            "claimed or running work",
            short="s",
        ),
    ] = None,
    not_updated_for_days: Annotated[
        int | None,
        Option(
            "Only purge jobs that have been quiesced this long (no state "
            "change for N days)"
        ),
    ] = None,
    yes: YesFlag = False,
    output_json: JsonFlag = False,
) -> None:
    """Purge (delete) jobs from a queue

    Purge is the deleting verb, as `dead-letters purge` is; `dags clear` is
    the verb that re-runs work.

    Only queued and waiting jobs by default -- work that has not started.
    A CLAIMED or RUNNING job is being executed by a worker right now, and
    deleting its row does not stop the worker: it strands the run, so it
    takes an explicit `--state claimed` / `--state running`.
    """

    validate_state(state)
    if not queue.strip():
        fail(
            "Queue name must not be empty",
            "Refusing to run: an empty name filters nothing and would "
            "target every job.",
        )

    states = (state,) if state else PURGE_QUEUE_STATES

    # Build description -- it names the STATES, because that is the part
    # of "delete all jobs" an operator can be wrong about
    desc = f"queue '{queue}' in state {'/'.join(states)}"
    if not_updated_for_days:
        desc += f", not updated for {not_updated_for_days} days"

    if not confirm_destructive(
        f"Delete all jobs in {desc}? This is permanent", yes=yes
    ):
        echo("Cancelled")
        return

    database, api = await get_api(options)
    try:
        count = await api.purge_queue(
            queue=queue,
            states=states,
            not_updated_for_days=not_updated_for_days,
        )

        if output_json:
            echo_json({"queue": queue, "states": list(states), "deleted": count})
        else:
            print_success(f"Deleted {count} job(s) from {desc}")

    finally:
        await database.disconnect()


@command(name=f"{GROUP} queues pause")
async def queues_pause(
    options: JobsOptions, queue: QueueName, output_json: JsonFlag = False
) -> None:
    """Pause a queue (workers stop claiming from it immediately)"""

    database, api = await get_api(options)
    try:
        control = await api.pause_queue(queue)
        if output_json:
            echo_json(control.to_json())
        else:
            print_success(f"Queue '{queue}' paused")
    finally:
        await database.disconnect()


@command(name=f"{GROUP} queues resume")
async def queues_resume(
    options: JobsOptions, queue: QueueName, output_json: JsonFlag = False
) -> None:
    """Resume a paused queue"""

    database, api = await get_api(options)
    try:
        control = await api.resume_queue(queue)
        if output_json:
            echo_json(control.to_json())
        else:
            print_success(f"Queue '{queue}' resumed")
    finally:
        await database.disconnect()


def _parse_optional_limit(value: str | None, option: str) -> int | None | Unset:
    """Parse an N|none CLI limit value; absent option means 'leave alone'.

    ``none`` (exactly: :data:`~hyperdjango.conf.NONE_LITERAL`) is the one
    spelling of "no limit"; the range each value must lie in is the admin
    API's (a threshold of 0 is refused there, not read as "off")."""
    if value is None:
        return UNSET
    if value == NONE_LITERAL:
        return None
    try:
        return int(value)
    except ValueError:
        fail(f"{option} must be an integer or 'none' (got '{value}')", code=2)


def _echo_queue_control(control: dict[str, JSONValue]) -> None:
    lane_limited = control["lane_limits"]
    # The scope is printed ON the two limits and not only as its own line:
    # "Max active jobs: 4" means something different per queue and per lane,
    # and an operator reading one number should never have to look further
    # down the screen to find out which of the two it is.
    scope = " PER lane" if lane_limited else ""
    echo(f"Paused:              {'yes' if control['paused'] else 'no'}")
    echo(
        f"Max active jobs:     {_fmt_limit(control['max_active_jobs'])}{scope}"
        " (claimed+running cap; '-' = unlimited)"
    )
    echo(
        f"Rate limit:          {_fmt_limit(control['rate_limit'])}"
        f" start(s) per {control['rate_period_seconds']:g}s{scope}"
        " ('-' = unlimited)"
    )
    echo(
        f"Lane limits:    {'yes' if lane_limited else 'no'}"
        + (
            " (each lane gets the limits above; jobs with no key"
            " form one lane of their own)"
            if lane_limited
            else " (limits count queue-wide; lane is inert labelling)"
        )
    )
    echo(
        f"Max pending/owner:   {_fmt_limit(control['max_pending_per_owner'])}"
        " (live jobs one jorb.owner may have, decided at enqueue; '-' = unlimited)"
    )
    threshold = control["circuit_failure_threshold"]
    if threshold is None:
        echo("Circuit breaker:     off (no failure threshold)")
    else:
        echo(
            f"Circuit breaker:     opens after "
            + (
                f"{threshold} consecutive failure(s) "
                if control["circuit_failure_window_seconds"] is None
                else f"{threshold} failure(s) within "
                f"{control['circuit_failure_window_seconds']}s "
            )
            + f"of one job class; holds it {control['circuit_recovery_seconds']:g}s, "
            f"then one probe (lease {control['circuit_probe_lease_seconds']:g}s)"
        )
    if (
        lane_limited
        and control["max_active_jobs"] is None
        and (control["rate_limit"] is None)
    ):
        # Loud, because it is the one way to misread the flag: it RE-SCOPES
        # limits and adds none, so switched on alone it changes nothing at all.
        print_warning(
            "Lane limits are on but this queue has no limit to re-scope: "
            "set --max-active-jobs and/or --rate-limit, or the flag does "
            "nothing."
        )


@command(name=f"{GROUP} queues limits")
async def queues_limits(
    options: JobsOptions,
    queue: QueueName,
    max_active_jobs: Annotated[
        str | None,
        Option("Cap on claimed+running jobs (integer, or 'none' for unlimited)"),
    ] = None,
    rate_limit: Annotated[
        str | None,
        Option("Max job starts per rate period (integer, or 'none' for unlimited)"),
    ] = None,
    rate_period_seconds: Annotated[
        float | None, Option("Rate limit window in seconds (default window: 60)")
    ] = None,
    lane_limits: Annotated[
        bool | None,
        Option(
            "Count the limits above PER job lane instead of per queue "
            "(fair share between tenants); re-scopes the limits, adds none"
        ),
    ] = None,
    max_pending_per_owner: Annotated[
        str | None,
        Option(
            "Most live jobs one job owner may have on the queue, refused at "
            "enqueue past it (integer, or 'none' for unlimited)"
        ),
    ] = None,
    circuit_failure_threshold: Annotated[
        str | None,
        Option(
            "Consecutive failures of one job class that open its circuit "
            "breaker (a positive integer, or 'none' to turn the breaker off)"
        ),
    ] = None,
    circuit_failure_window_seconds: Annotated[
        str | None,
        Option(
            "Count the circuit's failures in a ROLLING window of this many "
            "seconds, successes between them notwithstanding (integer, or "
            "'none' for consecutive counting)"
        ),
    ] = None,
    circuit_recovery_seconds: Annotated[
        float | None,
        Option("Seconds an open circuit holds its class before one probe"),
    ] = None,
    circuit_probe_lease_seconds: Annotated[
        float | None,
        Option("Seconds a half-open probe holds the circuit before it lapses"),
    ] = None,
    output_json: JsonFlag = False,
) -> None:
    """Set (or show, with no options) a queue's limits and circuit breaker

    Only the options you pass are changed; workers enforce the new values
    on their very next claim attempt, and enqueues the owner limit on their
    next enqueue.

    --max-pending-per-owner caps the LIVE jobs (queued, claimed, running,
    waiting) one `owner` may have on this queue: an enqueue past it is
    refused with OwnerLimitExceeded and writes nothing. Jobs with no owner
    are never counted.

    --circuit-failure-threshold turns on the per-job-class circuit breaker: after N
    consecutive failed attempts of one class its circuit opens and its jobs
    are HELD (never refused, never dead-lettered) for
    --circuit-recovery-seconds; then exactly one claim across the fleet
    takes a probe. The probe's success closes the circuit, its failure
    re-opens it. With --circuit-failure-window-seconds W the N failures are counted
    in the last W seconds
    instead of in a row, so a class that fails often between successes
    opens too. See `circuits list`.

    --lane-limits re-scopes THIS queue's --max-active-jobs and
    --rate-limit to each distinct job `lane`, so one tenant filling
    its own share cannot starve the others. It adds no limit of its own:
    on a queue with neither limit set it changes nothing. Jobs with no
    lane form one lane of their own and are never hidden by it.
    """
    mc = _parse_optional_limit(max_active_jobs, "--max-active-jobs")
    rl = _parse_optional_limit(rate_limit, "--rate-limit")
    mpo = _parse_optional_limit(max_pending_per_owner, "--max-pending-per-owner")
    cft = _parse_optional_limit(
        circuit_failure_threshold, "--circuit-failure-threshold"
    )
    cfw = _parse_optional_limit(
        circuit_failure_window_seconds, "--circuit-failure-window-seconds"
    )

    database, api = await get_api(options)
    try:
        if (
            isinstance(mc, Unset)
            and isinstance(rl, Unset)
            and rate_period_seconds is None
            and lane_limits is None
            and isinstance(mpo, Unset)
            and isinstance(cft, Unset)
            and isinstance(cfw, Unset)
            and circuit_recovery_seconds is None
            and circuit_probe_lease_seconds is None
        ):
            # No changes requested: show the current control row.
            control = await api.get_queue_control(queue)
            if output_json:
                echo_json(control)
                return
            if not control:
                print_warning(
                    f"Queue '{queue}' has no control row (unpaused, unlimited defaults)"
                )
                return
            echo(f"\n{Colors.BOLD}Queue '{queue}' controls{Colors.ENDC}")
            _echo_queue_control(control)
            return

        try:
            control = await api.set_queue_control(
                queue,
                max_active_jobs=mc,
                rate_limit=rl,
                rate_period_seconds=rate_period_seconds,
                lane_limits=lane_limits,
                max_pending_per_owner=mpo,
                circuit_failure_threshold=cft,
                circuit_failure_window_seconds=cfw,
                circuit_recovery_seconds=circuit_recovery_seconds,
                circuit_probe_lease_seconds=circuit_probe_lease_seconds,
            )
        except ValueError as exc:
            fail(str(exc), code=2)
        if output_json:
            echo_json(control.to_json())
            return
        print_success(f"Queue '{queue}' limits updated")
        _echo_queue_control(control.to_json())

    finally:
        await database.disconnect()


@command(name=f"{GROUP} queues pending")
async def queues_pending(
    options: JobsOptions,
    queue: QueueName,
    owner: Annotated[str, Argument("The owner key the jobs were enqueued with")],
    output_json: JsonFlag = False,
) -> None:
    """Show one owner's live jobs on a queue against its per-owner limit

    Live is queued, claimed, running or waiting: what --max-pending-per-owner
    counts when the next enqueue for this owner arrives.
    """
    database, api = await get_api(options)
    try:
        report = await api.pending_for_owner(queue, owner)
        if output_json:
            echo_json(report)
            return
        limit = report["limit"]
        echo(
            f"Owner {owner!r} on queue '{queue}': {report['pending']} live job(s)"
            + (
                f" of {limit} allowed"
                if limit is not None
                else " (the queue sets no per-owner limit)"
            )
        )
        if limit is not None and report["pending"] >= limit:
            print_warning("At the limit: the next enqueue for this owner is refused.")
    finally:
        await database.disconnect()


command_group(f"{GROUP} circuits", help="Manage per-job-class circuit breakers")


@command(name=f"{GROUP} circuits list")
async def circuits_list(
    options: JobsOptions,
    queue: Annotated[
        str | None, Argument("Only this queue's circuits (default: every queue)")
    ] = None,
    open_only: Annotated[
        bool, Option("Only circuits that are open or half-open", name="open")
    ] = False,
    output_json: JsonFlag = False,
) -> None:
    """List the per-job-class circuit breakers (jorb_circuit)

    A circuit is HOLDING when the claim skips its class right now: open
    inside the queue's recovery window, or half-open while a probe holds its
    lease. Held jobs stay queued -- never refused, never dead-lettered.
    """
    database, api = await get_api(options)
    try:
        circuits = await api.list_circuits(queue, include_closed=not open_only)
        if output_json:
            echo_json(circuits)
            return
        if not circuits:
            print_warning("No circuits (no job class has failed on a breaker queue)")
            return
        headers = [
            "Queue",
            "Job class",
            "State",
            "Failures",
            "Holding",
            "Queued",
            "Recovers at",
            "Probe",
            "Probes",
        ]
        rows = [
            [
                c["queue"],
                c["job_name"],
                c["state"],
                str(c["failure_count"]),
                "yes" if c["holding"] else "no",
                "-" if c["queued_jobs"] is None else str(c["queued_jobs"]),
                c["recovers_at"] or "-",
                "-"
                if c["probe_job_id"] is None
                else f"{c['probe_job_id']} until {c['probe_expires_at']}",
                str(c["probes_taken"]),
            ]
            for c in circuits
        ]
        print_table(headers, rows, max_width=200)
    finally:
        await database.disconnect()


@command(name=f"{GROUP} circuits reset")
async def circuits_reset(
    options: JobsOptions,
    queue: QueueName,
    job_name: Annotated[str, Argument("The job class whose circuit to close")],
    output_json: JsonFlag = False,
) -> None:
    """Close one circuit by hand: its held jobs are claimed on the next claim

    The operator's "the dependency is back": the failure count goes to zero
    and any probe lease is released. The next failure counts from one.
    """
    database, api = await get_api(options)
    try:
        try:
            reset = await api.reset_circuit(queue, job_name)
        except CircuitNotFound as missing:
            fail(str(missing))
    finally:
        await database.disconnect()
    if output_json:
        echo_json(reset.to_json())
    else:
        print_success(f"Circuit for {job_name} on queue '{queue}' closed")


@command(name=f"{GROUP} queues show")
async def queues_show(
    options: JobsOptions, queue: QueueName, output_json: JsonFlag = False
) -> None:
    """Show one queue's controls and statistics"""

    database, api = await get_api(options)
    try:
        control = await api.get_queue_control(queue)
        stats = await api.queue_stats(queue=queue)

        if output_json:
            echo_json({"control": control, "stats": stats})
            return

        if not control and not stats:
            print_warning(f"Queue '{queue}' has no jobs and no control row")
            return

        echo(f"\n{Colors.BOLD}Queue '{queue}'{Colors.ENDC}")
        echo("-" * 50)
        if control:
            _echo_queue_control(control)
        else:
            echo("No control row (unpaused, unlimited defaults)")

        if stats:
            s = stats[0]
            echo(f"\n{Colors.BOLD}Depths:{Colors.ENDC}")
            for state in (
                "queued",
                "scheduled",
                "claimed",
                "running",
                "waiting",
                "finished",
                "dead_lettered",
                "cancelled",
                "skipped",
            ):
                echo(f"  {state:12} {s[state]}")
            echo(f"  {'total':12} {s['total']}")
            if s.get("backlog_oldest_age_seconds"):
                age_min = int(s["backlog_oldest_age_seconds"]) // 60
                echo(f"\nOldest queued job: {age_min} minute(s) old")

    finally:
        await database.disconnect()


# =========================================================================
# Worker Management Commands
# =========================================================================


command_group(f"{GROUP} workers", help="Manage workers")


def _worker_status(worker: dict) -> str:
    """Human status of a registry row: live / not claiming / stale / shutdown.

    "not claiming" outranks "live" because it is the more specific truth: the
    worker is beating and would show up as fleet capacity, but abandoned job
    threads fill its pool and it is claiming nothing (see `doctor`'s
    job_threads check)."""
    if worker["shutdown_at"]:
        return "shutdown"
    if not worker["live"]:
        return "stale"
    return "not claiming" if worker["not_claiming"] else "live"


def _worker_threads(worker: dict) -> str:
    """`abandoned/pool` for a registry row, or `-` if it reported no pool."""
    if not worker["job_threads"]:
        return "-"
    return f"{worker['job_threads_abandoned']}/{worker['job_threads']}"


@command(name=f"{GROUP} workers list")
async def workers_list(options: JobsOptions, output_json: JsonFlag = False) -> None:
    """List registered workers (live and recently dead)"""

    database, api = await get_api(options)
    try:
        workers = await api.list_workers()

        if output_json:
            echo_json(workers)
        else:
            if not workers:
                print_warning("No registered workers")
                return

            headers = [
                "ID",
                "Host",
                "PID",
                "Queue",
                # What this worker will CLAIM, not just that it is alive:
                # a fleet mid-deploy has workers on two versions and the
                # answer to "why is that job still queued?" is this column.
                "App Version",
                "Status",
                "Threads",
                "Last Seen",
                "Current Job",
            ]
            rows = []
            for w in workers:
                job = (
                    f"{w['current_job_id']} ({w['current_job_name']})"
                    if w["current_job_id"]
                    else "-"
                )
                rows.append(
                    [
                        str(w["id"]),
                        w["host"],
                        str(w["pid"]),
                        w["queue"],
                        w["app_version"] or "-",
                        _worker_status(w),
                        _worker_threads(w),
                        "-"
                        if w["last_seen_age_seconds"] is None
                        else f"{naturaldelta(w['last_seen_age_seconds'])} ago",
                        job,
                    ]
                )

            print_table(headers, rows, max_width=120)

    finally:
        await database.disconnect()


@command(name=f"{GROUP} workers stats")
async def workers_stats(options: JobsOptions, output_json: JsonFlag = False) -> None:
    """Show worker registry statistics"""

    database, api = await get_api(options)
    try:
        stats = await api.worker_stats()

        if output_json:
            echo_json(stats)
        else:
            echo(f"\n{Colors.BOLD}Worker Statistics{Colors.ENDC}")
            echo("-" * 50)
            echo(f"Live workers:      {stats['workers_live']}")
            echo(f"Stale workers:     {stats['stale_workers']}")
            echo(f"Shut down:         {stats['shutdown_workers']}")
            echo(f"Total registered:  {stats['total_registered']}")

            if stats["per_queue"]:
                echo(f"\n{Colors.BOLD}Live Workers by Queue:{Colors.ENDC}")
                headers = ["Queue", "Live Workers"]
                rows = [
                    [queue, str(count)]
                    for queue, count in sorted(stats["per_queue"].items())
                ]
                print_table(headers, rows)

    finally:
        await database.disconnect()


# =========================================================================
# Dead Letter Commands
# =========================================================================


command_group(
    f"{GROUP} dead-letters",
    help="The dead-lettered jobs (retries exhausted): list, retry, purge",
)

#: The selection every dead-letter verb takes: ids, and/or the queue and job
#: class they are of.
DeadLetterIds = Annotated[
    tuple[int, ...], Argument("Dead-lettered job ids (none: by the filters)")
]
DeadLetterQueue = Annotated[str | None, Option("Only those on this queue", short="q")]
DeadLetterJobName = Annotated[
    str | None, Option("Only those of this job class (its exact name)")
]
EveryDeadLetter = Annotated[
    bool, Option("Every dead letter (when no id or filter is given)", name="all")
]
DryRun = Annotated[bool, Option("Say which it would act on, and change nothing")]


def dead_letter_selection(
    job_ids: tuple[int, ...],
    queue: str | None,
    job_name: str | None,
    every: bool,
) -> db.DeadLetterSelection:
    """The selection a bulk dead-letter verb acts on, or a usage error: one
    that names nothing must say ``--all``, so an empty command line never
    acts on every dead letter by accident."""
    selection = db.DeadLetterSelection(
        job_ids=job_ids or None, queue=queue, job_name=job_name
    )
    if selection.everything and not every:
        fail(
            "Name the dead letters: job ids, --queue, --job-name, or --all for "
            "every one",
            code=2,
        )
    if every and not selection.everything:
        fail("--all names every dead letter; give it alone", code=2)
    return selection


@command(name=f"{GROUP} dead-letters list")
async def dead_letters_list(
    options: JobsOptions,
    queue: DeadLetterQueue = None,
    job_name: DeadLetterJobName = None,
    limit: Annotated[PageLimit, Option("Max rows listed", short="l")] = 100,
    output_json: JsonFlag = False,
) -> None:
    """List the dead-lettered jobs, newest first"""

    database, api = await get_api(options)
    try:
        letters = api.dead_letters
        jobs = [
            letters.describe(job)
            for job in await letters.list(of=queue, job_name=job_name, limit=limit)
        ]

        if output_json:
            echo_json(jobs)
        else:
            if not jobs:
                print_success("No dead-lettered jobs")
                return

            print_warning(f"Found {len(jobs)} permanently failed job(s):")

            headers = ["ID", "Queue", "Job Class", "Error Count", "Last Error"]
            rows = []
            for job in jobs:
                error_msg = job["error_message"] or ""
                if len(error_msg) > 40:
                    error_msg = error_msg[:37] + "..."

                rows.append(
                    [
                        str(job["id"]),
                        job["queue"],
                        job["job_name"],
                        str(job["error_count"]),
                        error_msg,
                    ]
                )

            print_table(headers, rows)

    finally:
        await database.disconnect()


@command(name=f"{GROUP} dead-letters retry")
async def dead_letters_retry(
    options: JobsOptions,
    job_ids: DeadLetterIds = (),
    queue: DeadLetterQueue = None,
    job_name: DeadLetterJobName = None,
    every: EveryDeadLetter = False,
    dry_run: DryRun = False,
    reason: Reason = None,
    output_json: JsonFlag = False,
) -> None:
    """Requeue dead-lettered jobs: by id, by queue and job class, or --all

    One statement for any number. Each job keeps its id and its checkpoints
    and gets a fresh error budget. An id that is not dead-lettered is named
    and the command exits 1 (a cancelled job is run again with `jobs rerun
    --resume`, a finished one with `jobs rerun`).
    """

    selection = dead_letter_selection(job_ids, queue, job_name, every)
    database, api = await get_api(options)
    try:
        outcome = await api.dead_letters.retry(
            selection.job_ids,
            of=selection.queue,
            job_name=selection.job_name,
            actor=CLI_ACTOR,
            reason=reason,
            dry_run=dry_run,
        )
    finally:
        await database.disconnect()
    if output_json:
        echo_json(outcome.to_json())
    else:
        verb = "Would requeue" if dry_run else "Requeued"
        print_success(
            f"{verb} {len(outcome.taken)} dead-lettered job(s)"
            + (f": {', '.join(str(i) for i in outcome.taken)}" if outcome.taken else "")
            + ("" if dry_run else " (error counts reset to 0)")
        )
        for refused in outcome.refused:
            print_error(refused.detail)
    if outcome.refused:
        raise SystemExit(1)


@command(name=f"{GROUP} dead-letters purge", destructive=True)
async def dead_letters_purge(
    options: JobsOptions,
    job_ids: DeadLetterIds = (),
    queue: DeadLetterQueue = None,
    job_name: DeadLetterJobName = None,
    every: EveryDeadLetter = False,
    dry_run: DryRun = False,
    yes: YesFlag = False,
    output_json: JsonFlag = False,
) -> None:
    """Delete dead-lettered jobs (permanent!): by id, by queue and job class, or --all

    Their history, steps and tags go with them -- the dead letter was the
    record of what failed, so it asks first unless -y/--yes.
    """

    selection = dead_letter_selection(job_ids, queue, job_name, every)
    if not dry_run and not confirm_destructive(
        "Delete the dead-lettered jobs named? This is permanent", yes=yes
    ):
        echo("Cancelled")
        return
    database, api = await get_api(options)
    try:
        purged = await api.purge_dead_letters(selection, dry_run=dry_run)
    finally:
        await database.disconnect()
    if output_json:
        echo_json({"dry_run": dry_run, "purged": purged})
        return
    verb = "Would delete" if dry_run else "Deleted"
    print_success(
        f"{verb} {len(purged)} dead-lettered job(s)"
        + (f": {', '.join(str(i) for i in purged)}" if purged else "")
    )


# =========================================================================
# Metrics Commands
# =========================================================================


@command(name=f"{GROUP} stats")
async def jobs_stats(
    options: JobsOptions,
    queue: QueueFilter = None,
    since_hours: SinceHours = 24,
    output_json: JsonFlag = False,
) -> None:
    """Show the job system's stats: rates, counts and levels (a snapshot; /metrics is the scrape)"""

    database, api = await get_api(options)
    try:
        since = utc_now() - timedelta(hours=since_hours)
        snapshot = await api.get_stats(since=since, queue=queue)

        if output_json:
            echo_json(snapshot)
        else:
            echo(f"\n{Colors.BOLD}System Stats (last {since_hours}h){Colors.ENDC}")
            if queue:
                echo(f"Queue: {queue}")
            echo("-" * 50)

            # Throughput first and next to arrivals, because the
            # comparison IS the answer: arrivals sustained above
            # completions is what "falling behind" means, and neither
            # number says it alone.
            throughput = snapshot["throughput_per_second"]
            arrivals = snapshot["arrival_rate_per_second"]
            echo(f"Throughput:        {throughput:.2f} jobs/s (finished)")
            echo(f"Arrivals:          {arrivals:.2f} jobs/s (created)")
            verdict = "falling behind" if arrivals > throughput else "keeping up"
            echo(f"Balance:           {arrivals - throughput:+.2f} jobs/s ({verdict})")
            echo(
                f"Retry Pressure:    {snapshot['retry_rate_per_second']:.2f} attempts/s"
            )
            echo(
                f"Dead-lettered:     {snapshot['dead_lettered_per_second']:.4f} jobs/s"
            )
            echo(f"Finished:          {snapshot['finished_count']}")
            echo(f"Dead-lettered:           {snapshot['dead_lettered_count']}")
            echo(f"Cancelled:         {snapshot['cancelled_count']}")
            echo(f"Skipped:           {snapshot['skipped_count']}")
            echo(f"Avg Duration:      {snapshot['avg_duration_seconds']:.2f}s")
            echo(f"Avg Queue Wait:    {snapshot['avg_wait_seconds']:.2f}s")
            echo(f"Max Queue Wait:    {snapshot['max_wait_seconds']:.2f}s")

            backlog = snapshot["backlog"]
            inflight = snapshot["inflight"]
            echo(
                f"Backlog:           {backlog['backlog_depth']} claimable, "
                f"oldest ready {naturaldelta(backlog['backlog_oldest_age_seconds'])}"
            )
            echo(
                f"In Flight:         {inflight['inflight']} "
                f"({inflight['stuck']} stuck > "
                f"{naturaldelta(inflight['stuck_after_seconds'])}, "
                f"oldest {naturaldelta(inflight['inflight_oldest_age_seconds'])})"
            )

            # The cliff: at 1.0 every NOTIFY-issuing transaction fails,
            # which means no job can be enqueued or completed anywhere.
            usage = snapshot["notify_queue_usage"]
            echo(f"NOTIFY Queue:      {usage:.1%} used")

            storage = snapshot["storage"]
            echo(f"Dead Tuples:       {storage['dead_tuple_ratio']:.1%} of jorb")

            if backlog.get("per_queue"):
                echo(f"\n{Colors.BOLD}Backlog by Queue:{Colors.ENDC}")
                for qname, stats in sorted(backlog["per_queue"].items()):
                    echo(
                        f"  {qname:20} depth {stats['backlog_depth']:<8} "
                        f"oldest ready "
                        f"{naturaldelta(stats['backlog_oldest_age_seconds'])}"
                    )

            if storage.get("tables"):
                echo(f"\n{Colors.BOLD}Storage:{Colors.ENDC}")
                for tname, stats in sorted(storage["tables"].items()):
                    echo(
                        f"  {tname:14} {format_byte_size(stats['total_bytes'], binary=True):>10} "
                        f"total ({format_byte_size(stats['table_bytes'], binary=True)} table + "
                        f"{format_byte_size(stats['index_bytes'], binary=True)} index), "
                        f"dead {stats['dead_tuple_ratio']:.1%}"
                    )

            if snapshot.get("state_counts"):
                echo(f"\n{Colors.BOLD}Jobs Created in Window, by State:{Colors.ENDC}")
                for state, count in sorted(snapshot["state_counts"].items()):
                    echo(f"  {state:12} {count}")

            if snapshot.get("top_errors"):
                echo(f"\n{Colors.BOLD}Top Errors:{Colors.ENDC}")
                for error in snapshot["top_errors"][:5]:
                    echo(f"  {error['job_name']} ({error['error_count']})")
                    if error["latest_error"]:
                        msg = error["latest_error"][:60]
                        echo(f"    {msg}...")

    finally:
        await database.disconnect()


# =========================================================================
# Schedule Management Commands
# =========================================================================


command_group(f"{GROUP} schedules", help="Manage recurring schedules")


@command(name=f"{GROUP} schedules list")
async def schedule_list(
    options: JobsOptions,
    enabled: Annotated[
        bool | None,
        Option(
            "Only enabled schedules (--enabled) or only disabled ones "
            "(--no-enabled); neither lists both"
        ),
    ] = None,
    queue: QueueFilter = None,
    limit: Annotated[PageLimit, Option("Max results", short="l")] = 100,
    output_json: JsonFlag = False,
) -> None:
    """List recurring schedules"""

    database, api = await get_api(options)
    try:
        schedules = await api.list_schedules(
            enabled=enabled,
            queue=queue,
            limit=limit,
        )

        if output_json:
            echo_json(schedules)
        else:
            if not schedules:
                print_warning("No schedules found")
                return

            # A schedule's NAME is its identity on every surface -- the verbs
            # take it -- so it is the first column and never truncated; the
            # numeric id is internal (--json still carries the whole row).
            headers = [
                "Name",
                "Enabled",
                "Timing",
                "Queue",
                "Next Run",
                "Last Fired",
            ]
            rows = []
            for s in schedules:
                rows.append(
                    [
                        s["name"],
                        "✓" if s["enabled"] else "✗",
                        schedule_timing_label(s),
                        s["queue"],
                        s["next_run_at"].strftime("%Y-%m-%d %H:%M")
                        if s.get("next_run_at")
                        else "-",
                        s["last_fired_at"].strftime("%Y-%m-%d %H:%M")
                        if s.get("last_fired_at")
                        else "Never",
                    ]
                )

            print_table(headers, rows)
            echo(f"\nTotal: {len(schedules)} schedule(s)")

    finally:
        await database.disconnect()


@command(name=f"{GROUP} schedules show")
async def schedule_show(
    options: JobsOptions, name: ScheduleName, output_json: JsonFlag = False
) -> None:
    """Show schedule details"""

    database, api = await get_api(options)
    try:
        sched = await api.get_schedule(name)

        if not sched:
            fail(str(ScheduleNotFound(name)))

        if output_json:
            echo_json(sched)
        else:
            echo(f"\n{Colors.BOLD}Schedule: {sched['name']}{Colors.ENDC}")
            echo("-" * 60)
            echo(f"Enabled:               {'✓ Yes' if sched['enabled'] else '✗ No'}")
            echo(f"Description:           {sched.get('description') or '-'}")
            echo(f"\n{Colors.BOLD}Schedule:{Colors.ENDC}")
            if sched["every_seconds"] is not None:
                echo(
                    f"Interval:              every "
                    f"{seconds_text(sched['every_seconds'])} seconds"
                )
                echo(f"Anchor:                {sched['anchor']}")
            else:
                echo(f"Cron Expression:       {sched['cron']}")
                echo(f"Timezone:              {sched['timezone']}")
            echo(f"Next Run:              {sched.get('next_run_at')}")
            tenant = schedule_tenant(sched)
            echo(
                "Tenant:                "
                + ("-" if tenant is None else f"{tenant.kind.value}:{tenant.tenant_id}")
            )
            # Spelled out rather than printed as a bare integer: 0 is the
            # default and reads as "off", and the number alone does not say
            # whether it counts ticks that WILL be fired or dropped.
            backfill = sched["backfill_limit"]
            backfill_text = (
                "0 (missed ticks are skipped)"
                if backfill <= 0
                else f"{backfill} most recent missed tick(s)"
            )
            echo(f"Missed-Tick Backfill:  {backfill_text}")
            echo(f"\n{Colors.BOLD}Job Configuration:{Colors.ENDC}")
            if sched["dag_name"] is not None:
                echo(f"DAG:                   {sched['dag_name']}")
            else:
                echo(f"Job Class:             {sched['job_name']}")
            echo(f"Queue:                 {sched['queue']}")
            echo(f"Priority:              {sched['priority']}")
            echo(f"Capability:            {sched.get('capability') or '-'}")
            echo(f"Arguments:             {json_text(sched['kwargs'])}")
            echo(f"\n{Colors.BOLD}Safety Features:{Colors.ENDC}")
            echo(f"Max Active Runs:       {sched['max_active_runs']}")
            echo(f"Jitter (seconds):      {sched['jitter_seconds']}")
            echo(
                f"Backpressure Threshold:{sched.get('backpressure_threshold') or 'None'}"
            )
            echo(f"Disable After:         {sched['disable_after_failures']} failures")
            echo(f"\n{Colors.BOLD}Statistics:{Colors.ENDC}")
            echo(f"Total Runs:            {sched['run_count']}")
            echo(f"Fired:                 {sched['fired_count']}")
            echo(f"Failed:                {sched['failed_count']}")
            echo(f"Skipped:               {sched['skipped_count']}")
            echo(f"Consecutive Failures:  {sched['consecutive_failures']}")
            echo(f"Job Dead Letters:      {sched['consecutive_job_failures']} in a row")
            if sched["disabled_reason"]:
                echo(f"Disabled By Engine:    {sched['disabled_reason']}")
            echo(f"Last Run:              {sched.get('last_run_at') or 'Never'}")
            echo(f"Last Fired:            {sched.get('last_fired_at') or 'Never'}")
            echo(f"Last Failed:           {sched.get('last_failed_at') or 'Never'}")

    finally:
        await database.disconnect()


def _bound_by_position(
    options: JobsOptions,
    job_name: str,
    positional: list[JSONValue],
    named: dict[str, JSONValue],
) -> dict[str, JSONValue]:
    """``schedules add --args``: the positional values bound to the job's
    parameter names (``queue.named_arguments``, the binding
    ``JobQueue.schedule(args=)`` makes), beside ``named`` (``--kwargs``).

    A position means nothing without the task's signature, so the class is
    resolved exactly as a worker resolves the row's job_name: through a
    ``JobClassResolver`` over the deployment's ``[worker] jobs`` packages
    (and ``sys_path``). A deployment that declares none in its file -- its
    workers' ``--jobs`` are their command line's, which this command cannot
    see -- has no class this command may load, and ``--args`` is refused by
    name (exit 2) rather than guessed at; so is a name that does not resolve
    and values that do not fit the parameters."""
    worker = deployment_config(options).worker
    if not worker.jobs:
        fail(
            f"--args binds positions to {job_name}'s parameter names, which "
            "needs its class, and the deployment declares no [worker] jobs to "
            "resolve it from (a worker's --jobs are its own command line's): "
            "declare them in the config file, or give the arguments by name "
            "with --kwargs",
            code=2,
        )
    for entry in worker.sys_path:
        if entry not in sys.path:
            sys.path.append(entry)
    resolver = JobClassResolver(packages=worker.jobs)
    try:
        resolver.import_declared()
        job_class = resolver.resolve(job_name)
    except (
        JobClassRefused,
        JobPackageImportFailed,
        FileNotFoundError,
        TypeError,
    ) as unresolved:
        fail(f"--args: {unresolved}", code=2)
    target = job_class if job_class.fn is None else job_class.fn
    try:
        return named_arguments(target, job_class, positional, named)
    except TypeError as unfit:
        fail(f"--args: {unfit}", code=2)


@command(name=f"{GROUP} schedules add")
async def schedule_add(
    options: JobsOptions,
    name: Annotated[str, Argument("The schedule's unique name")],
    job_name: Annotated[
        str,
        Argument(
            "The job it enqueues: the class's dotted path (myapp.jobs.CleanupJob); "
            "a name declared with @job(name=...) only where that class is loaded. "
            "With --dag, the declared DAG each tick starts a run of"
        ),
    ],
    cron: Annotated[
        str | None,
        Argument(
            "When it fires: a cron expression (five fields, or six with a "
            "seconds column at the end). Omit it to give --every-seconds instead"
        ),
    ] = None,
    every_seconds: Annotated[
        float | None,
        Option(
            "Fire every SECONDS instead of on a cron expression: any positive "
            "number (0.5, 90, 25200), at the ticks anchor + k * SECONDS"
        ),
    ] = None,
    anchor: Annotated[
        str | None,
        Option(
            "With --every-seconds: the instant its ticks are counted from, ISO 8601 "
            "with an offset (default the Unix epoch, so --every-seconds 3600 is on the "
            "hour)"
        ),
    ] = None,
    queue: Annotated[str, Option("Target queue", short="q")] = "default",
    kwargs: Annotated[
        str | None, Option("The job's arguments, a JSON object (a job target)")
    ] = None,
    args: Annotated[
        str | None,
        Option(
            "The job's POSITIONAL arguments, a JSON array, bound to its task's "
            "parameters by position and stored by name beside --kwargs (as "
            "JobQueue.schedule(args=)). The class is resolved as a worker "
            "resolves it, from the deployment's [worker] jobs and sys_path; a "
            "deployment that declares none is refused (give --kwargs)"
        ),
    ] = None,
    params: Annotated[
        str | None,
        Option("Each run's params, a JSON object (a --dag target, as dags trigger)"),
    ] = None,
    tenant_kind: Annotated[
        str | None,
        Option("What --tenant-id names: tenant (the default) or organization"),
    ] = None,
    tenant_id: Annotated[
        int | None, Option("The tenant every fired job runs inside (default: none)")
    ] = None,
    priority: Annotated[
        int,
        Option(
            "Priority, LOWER is MORE urgent. Refused above the worker priority "
            "ceiling -- see --priority-ceiling",
            short="p",
        ),
    ] = 100,
    priority_ceiling: PriorityCeiling = None,
    capability: Annotated[str | None, Option("Required worker capability")] = None,
    timezone: Annotated[str, Option("Timezone")] = "UTC",
    max_active_runs: Annotated[
        int, Option("How many of its fired jobs may be in flight at once")
    ] = 1,
    jitter_seconds: Annotated[
        int, Option("Random delay of up to this many seconds per firing")
    ] = 0,
    backfill_limit: Annotated[
        int,
        Option(
            "How many MISSED ticks a recovering scheduler may catch up on "
            "(0 -- never backfill, which is what a scheduler that was down has "
            "always done). N fires the N most RECENT missed ticks and records "
            "the older ones as one summary skip; the bound is hard, so no "
            "outage can flood the queue"
        ),
    ] = 0,
    backpressure_threshold: Annotated[
        int,
        Option("Skip a firing while the target queue holds this many queued jobs"),
    ] = 1000,
    disable_after_failures: Annotated[
        int, Option("Disable the schedule after this many failures in a row")
    ] = 5,
    description: Annotated[str | None, Option("Schedule description")] = None,
    disabled: Annotated[bool, Option("Create schedule in disabled state")] = False,
    dag: Annotated[
        bool,
        Option(
            "The target is a declared DAG (@dag): each tick starts one run of it, "
            "for the tick, with --params as its params; --max-active-runs counts "
            "its live runs"
        ),
    ] = False,
    output_json: JsonFlag = False,
) -> None:
    """Create new recurring schedule

    Examples:
        hyper jobs schedules add daily-cleanup myapp.jobs.CleanupJob "0 2 * * *"
        hyper jobs schedules add hourly-report myapp.jobs.ReportJob "0 * * * *" --queue reports
        hyper jobs schedules add sync myapp.jobs.SyncJob "*/5 * * * *" --jitter-seconds 60 --max-active-runs 3
        hyper jobs schedules add roll myapp.jobs.RollupJob "0 * * * *" --backfill-limit 3
        hyper jobs schedules add heartbeat myapp.jobs.PingJob --every-seconds 15
        hyper jobs schedules add rebalance myapp.jobs.RebalanceJob --every-seconds 25200 --anchor 2026-01-01T02:00:00+00:00
        hyper jobs schedules add nightly-etl etl.nightly "0 2 * * *" --dag --params '{"region": "eu"}'
        hyper jobs schedules add acme-sync myapp.jobs.SyncJob "0 * * * *" --tenant-id 41 --tenant-kind organization
    """
    # The timing is the operator's arguments too: refused before a
    # connection is opened, by name.
    if (cron is None) == (every_seconds is None):
        fail(
            "give exactly one timing: a cron expression, or --every-seconds SECONDS",
            code=2,
        )
    anchor_at: datetime | None = None
    if anchor is not None:
        if every_seconds is None:
            fail(
                "--anchor counts --every-seconds' ticks; a cron expression has none",
                code=2,
            )
        try:
            anchor_at = datetime.fromisoformat(anchor)
        except ValueError as e:
            fail(f"--anchor {anchor!r} is not an ISO 8601 instant: {e}", code=2)
        if anchor_at.tzinfo is None:
            fail(
                f"--anchor {anchor!r} names no instant: give its offset "
                "(2026-01-01T02:00:00+00:00)",
                code=2,
            )
    ceiling = (
        priority_ceiling
        if priority_ceiling is not None
        else deployment_config(options).priority_ceiling
    )

    # Checked before a connection is opened, because this failure is about
    # the operator's arguments and not the database. The predicate and the
    # message are the client's, so the schedule door and the enqueue door
    # cannot drift; only the hint is CLI-shaped, since `JobClient(...)` is
    # not the thing an operator typing this command would change.
    try:
        validate_priority(priority, ceiling)
    except ValueError as e:
        fail(
            str(e),
            f"If this fleet really runs `hyper jobs worker --priority-ceiling {priority}` (or "
            f"higher), say so here too: `hyper jobs schedules add ... "
            f"--priority {priority} --priority-ceiling {priority}` (or declare "
            f"priority_ceiling in the config file, once, for every command).",
            code=2,
        )

    # The two safety features interact, and the interaction is invisible: a
    # backfill fires through the SAME path an on-time tick does, so
    # max_active_runs refuses backfilled ticks exactly as it refuses
    # duplicate on-time ones. The recovery needs backfill_limit + 1 slots (the
    # +1 is the currently-due tick, which the caller fires before the backfill
    # runs), so at the default max_active_runs 1 a backfill_limit of any size
    # fires nothing at all -- the feature is inert and says so nowhere. WARN
    # rather than refuse: "catch up on what you can, up to my concurrency" is a
    # legitimate thing to ask for, and the fires are ordered newest-first so
    # what survives the cap is the freshest. On stderr, so a scripted `schedule
    # add` still parses its stdout.
    if backfill_limit > 0 and backfill_limit + 1 > max_active_runs:
        print_warning(
            f"--backfill-limit {backfill_limit} needs --max-active-runs "
            f"{backfill_limit + 1} to land in full, and this schedule has "
            f"{max_active_runs}: a backfilled tick is refused by "
            f"max_active_runs exactly like an on-time one, and the "
            f"currently-due tick already occupies one slot. "
            f"{max_active_runs - 1 if max_active_runs > 1 else 0} of "
            f"{backfill_limit} backfilled tick(s) can fire per recovery; the "
            f"rest are recorded as `max_active_runs` skips. Fires go "
            f"newest-first, so the ticks lost are the oldest.",
            err=True,
        )

    # The whole schedule, refused by name before a connection is opened.
    job_kwargs: dict[str, Any] = {}
    if kwargs:
        try:
            job_kwargs = json.loads(kwargs)
        except json.JSONDecodeError as e:
            fail(f"Invalid JSON for --kwargs: {e}", code=2)
    if args is not None:
        if dag:
            fail("--args are a job's arguments; a DAG run takes --params", code=2)
        try:
            positional = json.loads(args)
        except json.JSONDecodeError as e:
            fail(f"Invalid JSON for --args: {e}", code=2)
        if not isinstance(positional, list):
            fail("--args is a JSON array of the job's positional arguments", code=2)
        job_kwargs = _bound_by_position(options, job_name, positional, job_kwargs)
    tenant: TenantRef | None = None
    if tenant_id is not None:
        try:
            kind = TenantKind(tenant_kind) if tenant_kind else TenantKind.TENANT
        except ValueError:
            fail(
                f"--tenant-kind {tenant_kind!r} is not one of "
                f"{', '.join(k.value for k in TenantKind)}",
                code=2,
            )
        tenant = TenantRef(tenant_id, kind=kind)
    elif tenant_kind is not None:
        fail(f"--tenant-kind {tenant_kind!r} names no tenant: give --tenant-id", code=2)
    try:
        spec = ScheduleSpec(
            name=name,
            job_name=None if dag else job_name,
            dag_name=job_name if dag else None,
            cron=cron,
            every_seconds=every_seconds,
            anchor=anchor_at,
            timezone=timezone,
            queue=queue,
            kwargs=job_kwargs,
            params=_params(params) or {},
            priority=priority,
            capability=capability,
            tenant=tenant,
            enabled=not disabled,
            max_active_runs=max_active_runs,
            jitter_seconds=jitter_seconds,
            backfill_limit=backfill_limit,
            backpressure_threshold=backpressure_threshold,
            disable_after_failures=disable_after_failures,
            description=description,
        )
    except ValueError as e:
        fail(str(e), code=2)

    database, api = await get_api(options, priority_ceiling=ceiling)
    problem: str | None = None
    try:
        sched = await api.create_schedule(spec, created_by=CLI_ACTOR)

        if output_json:
            echo_json(sched)
            return
        print_success(f"✓ Schedule created: {sched['name']}")
        echo(f"  Next run: {sched['next_run_at']}")
        echo(f"  Timing:   {schedule_timing_label(sched)}")
        echo(f"  Queue:    {sched['queue']}")

    except ValueError as e:
        # invalid cron expression, unknown time zone, a priority above the
        # ceiling (rejected up front, but the API checks it too), or a
        # name another schedule already has (ScheduleNameTaken)
        problem = str(e)
    except DatabaseError as e:
        # any other constraint the row violates
        problem = e.operator_message("Failed to create the schedule")
    finally:
        await database.disconnect()

    # reported after the connection is released, so a failing add still
    # exits non-zero without leaking the connection
    if problem is not None:
        fail(problem)


@command(name=f"{GROUP} schedules enable")
async def schedule_enable(
    options: JobsOptions, name: ScheduleName, output_json: JsonFlag = False
) -> None:
    """Enable a disabled schedule"""

    database, api = await get_api(options)
    try:
        try:
            sched = await api.enable_schedule(name)
        except LookupError as missing:
            fail(str(missing))
    finally:
        await database.disconnect()
    if output_json:
        echo_json(sched.to_json())
    else:
        print_success(f"✓ Schedule enabled: {sched.name}")


@command(name=f"{GROUP} schedules run")
async def schedule_run(
    options: JobsOptions, name: ScheduleName, output_json: JsonFlag = False
) -> None:
    """Fire a schedule now and print the id of the job that runs it

    Fired once, under the scheduler's row lock, as its next tick would be,
    then on to its following tick. A schedule running one job at a time with
    one in flight answers that job's id. A disabled schedule is refused: enable
    it first.
    """

    database, api = await get_api(options)
    try:
        try:
            fired = await api.run_schedule_now(name)
        except (ValueError, LookupError) as exc:
            fail(str(exc))
    finally:
        await database.disconnect()
    if output_json:
        echo_json(fired)
    else:
        print_success(f"✓ Schedule fired: {fired['name']} -> job {fired['job_id']}")


@command(name=f"{GROUP} schedules disable")
async def schedule_disable(
    options: JobsOptions, name: ScheduleName, output_json: JsonFlag = False
) -> None:
    """Disable an enabled schedule"""

    database, api = await get_api(options)
    try:
        try:
            sched = await api.disable_schedule(name)
        except LookupError as missing:
            fail(str(missing))
    finally:
        await database.disconnect()
    if output_json:
        echo_json(sched.to_json())
    else:
        print_success(f"✓ Schedule disabled: {sched.name}")


@command(name=f"{GROUP} schedules delete", destructive=True)
async def schedule_delete(
    options: JobsOptions,
    name: ScheduleName,
    yes: YesFlag = False,
    output_json: JsonFlag = False,
) -> None:
    """Delete a recurring schedule

    Asks first; `-y/--yes` answers for a script, the same flag every other
    destructive verb takes (`jobs delete`, `queues purge`).
    """

    if not confirm_destructive(f"Delete schedule {name}? This is permanent", yes=yes):
        echo("Cancelled")
        return

    database, api = await get_api(options)
    try:
        try:
            deleted = await api.delete_schedule(name)
        except LookupError as missing:
            fail(str(missing))
    finally:
        await database.disconnect()
    if output_json:
        echo_json(deleted.to_json())
    else:
        print_success(f"✓ Schedule deleted: {deleted.name}")


@command(name=f"{GROUP} schedules history")
async def schedule_history(
    options: JobsOptions,
    name: ScheduleName,
    result: Annotated[ScheduleResult | None, Option("Filter by result")] = None,
    limit: Annotated[PageLimit, Option("Max results", short="l")] = 50,
    output_json: JsonFlag = False,
) -> None:
    """Show schedule execution history"""

    database, api = await get_api(options)
    try:
        sched = await api.get_schedule(name)

        if not sched:
            fail(str(ScheduleNotFound(name)))

        history = await api.get_schedule_history(
            name, result_filter=result, limit=limit
        )

        if output_json:
            echo_json(history)
        else:
            if not history:
                print_warning(f"No execution history for {sched['name']}")
                return

            echo(f"\n{Colors.BOLD}Execution History: {sched['name']}{Colors.ENDC}")
            headers = ["Time", "Result", "Job ID", "Duration", "Details"]
            rows = []
            for h in history:
                result_icon = {
                    "fired": f"{Colors.OKGREEN}✓{Colors.ENDC}",
                    "failed": f"{Colors.FAIL}✗{Colors.ENDC}",
                    "skipped": f"{Colors.WARNING}-{Colors.ENDC}",
                }.get(h["result"], h["result"])

                details = ""
                if h["result"] == "skipped" and h.get("skip_reason"):
                    details = h["skip_reason"]
                elif h["result"] == "failed" and h.get("error_message"):
                    details = h["error_message"][:40]

                rows.append(
                    [
                        h["fired_at"].strftime("%Y-%m-%d %H:%M:%S")
                        if h.get("fired_at")
                        else "-",
                        result_icon,
                        str(h.get("job_id") or "-"),
                        f"{h['duration_ms']}ms" if h.get("duration_ms") else "-",
                        details,
                    ]
                )

            print_table(headers, rows)
            echo(f"\nTotal: {len(history)} execution(s)")

    finally:
        await database.disconnect()


@command(name=f"{GROUP} schedules stats")
async def schedule_stats(options: JobsOptions, output_json: JsonFlag = False) -> None:
    """Show execution statistics for all schedules"""

    database, api = await get_api(options)
    try:
        stats = await api.get_schedule_stats()

        if output_json:
            echo_json(stats)
        else:
            if not stats:
                print_warning("No schedules found")
                return

            echo(f"\n{Colors.BOLD}Schedule Statistics{Colors.ENDC}")
            headers = [
                "Name",
                "Enabled",
                "Runs",
                "Fired",
                "Failed",
                "Skipped",
                "Fired %",
                "Next",
            ]
            rows = []
            for s in stats:
                success_rate = s.get("fired_rate_pct")
                rate_str = f"{success_rate:.1f}%" if success_rate is not None else "-"

                # Color code success rate
                if success_rate is not None:
                    if success_rate >= 95:
                        rate_str = f"{Colors.OKGREEN}{rate_str}{Colors.ENDC}"
                    elif success_rate >= 80:
                        rate_str = f"{Colors.WARNING}{rate_str}{Colors.ENDC}"
                    else:
                        rate_str = f"{Colors.FAIL}{rate_str}{Colors.ENDC}"

                rows.append(
                    [
                        s["name"][:25],
                        "✓" if s["enabled"] else "✗",
                        str(s["run_count"]),
                        str(s["fired_count"]),
                        str(s["failed_count"]),
                        str(s["skipped_count"]),
                        rate_str,
                        s["next_run_at"].strftime("%m-%d %H:%M")
                        if s.get("next_run_at")
                        else "-",
                    ]
                )

            print_table(headers, rows)
            echo(f"\nTotal: {len(stats)} schedule(s)")

    finally:
        await database.disconnect()


# =========================================================================
# DAG Management Commands
# =========================================================================


command_group(
    f"{GROUP} dags",
    help="Declared DAGs and their runs: definitions, trigger, backfill, runs",
)

#: A DAG run's id, the handle every run verb takes.
DagRunId = Annotated[int, Argument("The DAG run's id")]

#: A declared DAG's name, its identity on every surface.
DagName = Annotated[str, Argument("The declared DAG's name (@dag)")]

#: Each run state's colour in the run tables.
_RUN_STATE_COLOURS: frozendict[str, str] = frozendict(
    {
        DagRunState.FINISHED.value: Colors.OKGREEN,
        DagRunState.FAILED.value: Colors.FAIL,
        DagRunState.CANCELLED.value: Colors.WARNING,
        DagRunState.RUNNING.value: Colors.OKCYAN,
        DagRunState.QUEUED.value: Colors.WARNING,
    }
)


def _run_state(state: str) -> str:
    """A run's stored state, coloured: read from the row, never derived."""
    colour = _RUN_STATE_COLOURS.get(state)
    return state if colour is None else f"{colour}{state}{Colors.ENDC}"


def _dag_completion_pct(run: DagRun) -> float:
    """Finished-job percentage from the run's counts."""
    if run.total_jobs == 0:
        return 0.0
    return 100.0 * run.finished_jobs / run.total_jobs


def _node_label(job: DagRunJob) -> str:
    """A run's job as ``dags show`` names it: its node, a mapped node's
    child with its index (``transform[3]``), or ``-``."""
    node = job.dag_node or "-"
    return node if job.map_index is None else f"{node}[{job.map_index}]"


def _instant(flag: str, text: str) -> datetime:
    """``text`` as an aware instant, or a usage error naming ``flag``."""
    try:
        value = datetime.fromisoformat(text)
    except ValueError as e:
        fail(f"{flag} {text!r} is not an ISO 8601 instant: {e}", code=2)
    if value.tzinfo is None:
        fail(
            f"{flag} {text!r} names no instant: give its offset "
            "(2026-11-01T02:00:00+00:00)",
            code=2,
        )
    return value


def _params(text: str | None) -> dict[str, Any] | None:
    """``--params`` as a JSON object, or a usage error."""
    if text is None:
        return None
    try:
        value = json.loads(text)
    except json.JSONDecodeError as e:
        fail(f"--params is not JSON: {e}", code=2)
    if not isinstance(value, dict):
        fail("--params is a JSON object ({...})", code=2)
    return value


@command(name=f"{GROUP} dags list")
async def dag_list(
    options: JobsOptions,
    history: Annotated[
        str | None,
        Option(
            "List the graph versions (spec hashes) this DAG's runs were built "
            "from instead, newest first"
        ),
    ] = None,
    params_schema: Annotated[
        str | None,
        Option(
            "Print this DAG's params schema instead: the JSON Schema of its "
            "declared params type, which every run's params are validated against"
        ),
    ] = None,
    output_json: JsonFlag = False,
) -> None:
    """List the declared DAGs (@dag), as their queues last wrote them"""
    database, api = await get_api(options)
    try:
        if params_schema is not None:
            definition = await api.get_dag_definition(params_schema)
            if definition is None:
                fail(f"DAG not found: {params_schema}")
            if definition["params_schema"] is None:
                if output_json:
                    echo("null")
                else:
                    print_warning(
                        f"DAG {params_schema} declares no params type: its runs "
                        "take any JSON object"
                    )
                return
            echo_json(definition["params_schema"])
            return
        if history is not None:
            if await api.get_dag_definition(history) is None:
                fail(f"DAG not found: {history}")
            versions = await api.dag_versions(history)
            if output_json:
                echo_json(versions)
                return
            if not versions:
                print_warning(f"DAG {history} has no runs yet")
                return
            print_table(
                ["Version", "Runs", "First Run", "Last Run"],
                [
                    [
                        v["spec_hash"][:12],
                        str(v["runs"]),
                        v["first_run_at"].strftime("%Y-%m-%d %H:%M"),
                        v["last_run_at"].strftime("%Y-%m-%d %H:%M"),
                    ]
                    for v in versions
                ],
            )
            return
        definitions = await api.list_dag_definitions()
        if output_json:
            echo_json(definitions)
            return
        if not definitions:
            print_warning("No DAGs declared")
            return
        print_table(
            [
                "Name",
                "Queue",
                "Nodes",
                "Version",
                "Max Runs",
                "Max Jobs",
                "SLA",
                "Timeout",
                "Running",
                "Queued",
            ],
            [
                [
                    d["name"],
                    d["queue"],
                    str(d["nodes"]),
                    d["spec_hash"][:12],
                    "-" if d["max_active_runs"] is None else str(d["max_active_runs"]),
                    "-" if d["max_active_jobs"] is None else str(d["max_active_jobs"]),
                    "-"
                    if d["sla_seconds"] is None
                    else f"{d['sla_seconds']}s from {d['sla_anchor']}",
                    "-"
                    if d["run_timeout_seconds"] is None
                    else f"{d['run_timeout_seconds']}s",
                    str(d["runs_running"]),
                    str(d["runs_queued"]),
                ]
                for d in definitions
            ],
        )
    finally:
        await database.disconnect()


@command(name=f"{GROUP} dags trigger")
async def dag_trigger(
    options: JobsOptions,
    name: DagName,
    params: Annotated[
        str | None, Option("The run's params: a JSON object every job reads")
    ] = None,
    logical_at: Annotated[
        str | None,
        Option(
            "The instant the run is for, ISO 8601 with an offset (default: now). "
            "One run per instant: a trigger for one that has a run answers it"
        ),
    ] = None,
    output_json: JsonFlag = False,
) -> None:
    """Start a run of a declared DAG

    Examples:
        hyper jobs dags trigger etl.nightly
        hyper jobs dags trigger etl.nightly --params '{"source": "api"}'
        hyper jobs dags trigger etl.nightly --logical-at 2026-11-01T02:00:00+00:00
    """
    document = _params(params)
    instant = None if logical_at is None else _instant("--logical-at", logical_at)
    database, api = await get_api(options)
    problem: str | None = None
    try:
        outcome = await api.trigger_dag(name, params=document, logical_at=instant)
        if output_json:
            echo_json(outcome.to_json())
        elif outcome.created:
            print_success(f"✓ DAG {name} run {outcome.dag_id} started")
        else:
            echo(
                f"DAG {name} already has run {outcome.dag_id} for that logical "
                "instant: nothing started"
            )
    except (ValueError, LookupError) as e:
        problem = str(e)
    finally:
        await database.disconnect()
    if problem is not None:
        fail(problem)


@command(name=f"{GROUP} dags limits")
async def dag_limits(
    options: JobsOptions,
    name: DagName,
    max_active_runs: Annotated[
        int | None,
        Option("Runs of this DAG running at once (0: unlimited)", ge=0),
    ] = None,
    max_active_jobs: Annotated[
        int | None,
        Option(
            "Jobs of one run queued, claimed or running at once (0: unlimited)", ge=0
        ),
    ] = None,
    output_json: JsonFlag = False,
) -> None:
    """Set a declared DAG's run limits

    Its queue writes the declaration's limits again when it next starts.
    """
    if max_active_runs is None and max_active_jobs is None:
        fail("give --max-active-runs and/or --max-active-jobs", code=2)
    database, api = await get_api(options)
    problem: str | None = None
    try:
        row = await api.set_dag_limits(
            name,
            max_active_runs=(
                UNSET if max_active_runs is None else (max_active_runs or None)
            ),
            max_active_jobs=(
                UNSET if max_active_jobs is None else (max_active_jobs or None)
            ),
        )
        if output_json:
            echo_json(row)
            return
        print_success(
            f"✓ DAG {name}: max_active_runs "
            f"{row['max_active_runs'] or 'unlimited'}, max_active_jobs "
            f"{row['max_active_jobs'] or 'unlimited'}"
        )
    except ValueError as e:
        problem = str(e)
    finally:
        await database.disconnect()
    if problem is not None:
        fail(problem)


@command(name=f"{GROUP} dags backfill")
async def dag_backfill(
    options: JobsOptions,
    name: DagName,
    start: Annotated[str, Option("The first logical date, ISO 8601 with an offset")],
    end: Annotated[str, Option("The last logical date, ISO 8601 with an offset")],
    max_active_runs: Annotated[
        int, Option("How many of the backfill's runs may be live at once", ge=1)
    ] = 1,
    schedule: Annotated[
        str | None,
        Option("The schedule whose ticks to walk, when the DAG has several"),
    ] = None,
    params: Annotated[
        str | None,
        Option("Every run's params, a JSON object (default: the schedule's kwargs)"),
    ] = None,
    output_json: JsonFlag = False,
) -> None:
    """Backfill a declared DAG over a range of its schedule's ticks

    One run per tick in [--start, --end], at most --max-active-runs live at
    once; the scheduler creates the rest as earlier ones end. A tick that
    already has a run is passed over, so running the same backfill again
    repeats nothing.

    Examples:
        hyper jobs dags backfill etl.nightly --start 2026-10-01T00:00:00+00:00 --end 2026-11-01T00:00:00+00:00 --max-active-runs 4
    """
    first = _instant("--start", start)
    last = _instant("--end", end)
    document = _params(params)
    database, api = await get_api(options)
    problem: str | None = None
    try:
        row = await api.create_backfill(
            name,
            start=first,
            end=last,
            max_active_runs=max_active_runs,
            schedule=schedule,
            params=document,
            created_by=CLI_ACTOR,
        )
        if output_json:
            echo_json(row)
        else:
            print_success(
                f"✓ Backfill {row['id']} of DAG {name}: {row['total_ticks']} tick(s), "
                f"{max_active_runs} live at most ({row['runs_created']} started)"
            )
    except (ValueError, LookupError) as e:
        problem = str(e)
    finally:
        await database.disconnect()
    if problem is not None:
        fail(problem)


@command(name=f"{GROUP} dags backfills")
async def dag_backfills(
    options: JobsOptions,
    name: Annotated[str | None, Option("Only this DAG's backfills")] = None,
    limit: Annotated[PageLimit, Option("Max results", short="l")] = 50,
    output_json: JsonFlag = False,
) -> None:
    """List backfills with their progress: a DAG's (ticks walked) and an asset
    selection's (partitions walked; ``hyper jobs assets backfill``)"""
    database, api = await get_api(options)
    try:
        rows = await api.list_backfills(name, limit=limit)
        if output_json:
            echo_json(rows)
            return
        if not rows:
            print_warning("No backfills found")
            return
        print_table(
            ["ID", "Of", "State", "Walked", "Created", "Live", "Finished", "Failed"],
            [
                [
                    str(b["id"]),
                    b["dag_name"]
                    if b["target"] == "dag"
                    else "assets " + ", ".join(b["asset_keys"]),
                    b["state"],
                    f"{b['walked']}/{b['total']}",
                    str(b["runs_created"]),
                    str(b["runs_queued"] + b["runs_running"]),
                    str(b["runs_finished"]),
                    str(b["runs_failed"] + b["runs_cancelled"]),
                ]
                for b in rows
            ],
        )
    finally:
        await database.disconnect()


@command(name=f"{GROUP} dags sla-misses")
async def dag_sla_misses(
    options: JobsOptions,
    name: Annotated[str | None, Option("Only this DAG's misses")] = None,
    limit: Annotated[PageLimit, Option("Max results", short="l")] = 50,
    output_json: JsonFlag = False,
) -> None:
    """List SLA misses, newest first: each run (or node) not finished by its
    SLA instant, what it was doing then, and whether its run is still going

    Examples:
        hyper jobs dags sla-misses
        hyper jobs dags sla-misses --name etl.nightly --json
    """
    database, api = await get_api(options)
    try:
        misses = await api.list_sla_misses(name, limit=limit)
        if output_json:
            echo_json([m.to_json() for m in misses])
            return
        if not misses:
            print_warning("No SLA misses recorded")
            return
        print_table(
            ["ID", "DAG", "Run", "Node", "Due", "Was", "Run now", "Callback"],
            [
                [
                    str(m.id),
                    m.dag_name,
                    str(m.dag_id),
                    m.node or "(run)",
                    m.due_at.isoformat(),
                    m.state,
                    f"{m.run_state.value}{' (open)' if m.open else ''}",
                    "-" if m.callback_job_id is None else str(m.callback_job_id),
                ]
                for m in misses
            ],
        )
    finally:
        await database.disconnect()


@command(name=f"{GROUP} dags cancel-backfill")
async def dag_cancel_backfill(
    options: JobsOptions,
    backfill_id: Annotated[int, Argument("The backfill's id")],
    reason: Reason = None,
    output_json: JsonFlag = False,
) -> None:
    """Cancel a running backfill and its live runs

    No further run is created, and every live job of its live runs is
    cancelled.
    """
    database, api = await get_api(options)
    problem: str | None = None
    try:
        row = await api.cancel_backfill(backfill_id, actor=CLI_ACTOR, reason=reason)
        if output_json:
            echo_json(row)
        else:
            print_success(f"✓ Backfill {row['id']} cancelled")
    except LookupError as e:
        problem = str(e)
    finally:
        await database.disconnect()
    if problem is not None:
        fail(problem)


def _report_clear(outcome: dict[str, Any], output_json: bool) -> None:
    if output_json:
        echo_json(outcome)
        return
    if not outcome["job_ids"]:
        print_warning(f"DAG run {outcome['dag_id']}: nothing to clear")
        return
    print_success(
        f"✓ DAG run {outcome['dag_id']}: {len(outcome['job_ids'])} node(s) cleared "
        f"({', '.join(outcome['nodes'])}); the run is {outcome['state']}"
    )
    if outcome["discarded_children"]:
        echo(
            f"  {outcome['discarded_children']} mapped child job(s) discarded: "
            "the mapped node expands again"
        )
    if outcome["cancelled_running"]:
        echo(
            "  asked to cancel, and cleared: "
            + ", ".join(str(i) for i in outcome["cancelled_running"])
        )


@command(name=f"{GROUP} dags clear")
async def dag_clear(
    options: JobsOptions,
    dag_id: DagRunId,
    node: Annotated[
        tuple[str, ...], Option("A node to clear (by name); repeat for several")
    ] = (),
    downstream: Annotated[
        bool, Option("Clear every node after them too (--no-downstream: only them)")
    ] = True,
    only_failed: Annotated[
        bool, Option("Of those, only the dead-lettered and cancelled ones")
    ] = False,
    resume: Annotated[
        bool,
        Option(
            "Keep the cleared nodes' DXE checkpoints and streams: completed "
            "steps fast-forward"
        ),
    ] = False,
    cancel_running: Annotated[
        bool,
        Option("Ask a node a worker holds to stop, and clear it anyway"),
    ] = False,
    reason: Reason = None,
    output_json: JsonFlag = False,
) -> None:
    """Clear nodes of a DAG run: put them -- and every node after them --
    back to be released again by the run's gate

    A cleared node is waiting again with its outcome gone (result, errors,
    branch), re-runs fresh (--resume keeps its checkpoints), and keeps its
    history and attempt logs. Nodes before it that finished stay finished. A
    run that had reached its outcome runs again. Recorded with you as the
    actor.

    Examples:
        hyper jobs dags clear 42 --node transform
        hyper jobs dags clear 42 --node transform --no-downstream --reason "bad input"
    """
    if not node:
        fail(
            "name the nodes to clear with --node (`dags rerun` clears them all)", code=2
        )
    database, api = await get_api(options)
    problem: str | None = None
    try:
        outcome = await api.clear_dag_run(
            dag_id,
            nodes=node,
            downstream=downstream,
            only_failed=only_failed,
            fresh=not resume,
            cancel_running=cancel_running,
            actor=CLI_ACTOR,
            reason=reason,
        )
        _report_clear(outcome.to_json(), output_json)
    except (ValueError, LookupError) as e:
        problem = str(e)
    finally:
        await database.disconnect()
    if problem is not None:
        fail(problem)


@command(name=f"{GROUP} dags rerun")
async def dag_rerun(
    options: JobsOptions,
    dag_id: DagRunId,
    only_failed: Annotated[
        bool, Option("Only its dead-lettered and cancelled nodes")
    ] = False,
    resume: Annotated[
        bool, Option("Keep the nodes' DXE checkpoints and streams")
    ] = False,
    cancel_running: Annotated[
        bool, Option("Ask nodes a worker holds to stop, and clear them anyway")
    ] = False,
    reason: Reason = None,
    output_json: JsonFlag = False,
) -> None:
    """Run a DAG run again, in place: every node cleared, the run back
    through admission

    The run keeps its id and logical instant (one run per instant); its jobs
    keep their history. --only-failed reruns its failed nodes and what was
    parked behind them.
    """
    database, api = await get_api(options)
    problem: str | None = None
    try:
        outcome = await api.rerun_dag_run(
            dag_id,
            only_failed=only_failed,
            fresh=not resume,
            cancel_running=cancel_running,
            actor=CLI_ACTOR,
            reason=reason,
        )
        _report_clear(outcome.to_json(), output_json)
    except (ValueError, LookupError) as e:
        problem = str(e)
    finally:
        await database.disconnect()
    if problem is not None:
        fail(problem)


MarkState = Annotated[
    Literal["finished", "dead_lettered", "skipped"],
    Option("The outcome to set"),
]

MarkResult = Annotated[
    str | None, Option("A finished job's result, as JSON (default: null)")
]


def _result(text: str | None) -> JSONValue:
    """``--result`` as a JSON value, or a usage error."""
    if text is None:
        return None
    try:
        value: JSONValue = json.loads(text)
    except json.JSONDecodeError as e:
        fail(f"--result is not JSON: {e}", code=2)
    return value


def _report_mark(outcome: dict[str, Any], output_json: bool) -> None:
    if output_json:
        echo_json(outcome)
        return
    run = (
        ""
        if outcome["dag_id"] is None
        else f"; DAG run {outcome['dag_id']} is {outcome['run_state']}"
    )
    print_success(
        f"✓ Job {outcome['job_id']} marked {outcome['state']} "
        f"(was {outcome['previous']}){run}"
    )


@command(name=f"{GROUP} dags mark")
async def dag_mark(
    options: JobsOptions,
    dag_id: DagRunId,
    node: Annotated[str, Option("The node, by name")],
    state: MarkState,
    result: MarkResult = None,
    reason: Reason = None,
    output_json: JsonFlag = False,
) -> None:
    """Set a DAG node's outcome by hand: finished, dead_lettered or skipped

    Its downstream follows as from a worker's outcome (a dead letter marked
    finished releases what waits on it); no job hook runs. Refused while a
    worker holds the node.

    Examples:
        hyper jobs dags mark 42 --node load --state finished --reason "loaded by hand"
        hyper jobs dags mark 42 --node extract --state finished --result '[1, 2]'
    """
    value = _result(result)
    database, api = await get_api(options)
    problem: str | None = None
    try:
        outcome = await api.mark_dag_node(
            dag_id, node, state, result=value, actor=CLI_ACTOR, reason=reason
        )
        _report_mark(outcome.to_json(), output_json)
    except (ValueError, LookupError) as e:
        problem = str(e)
    finally:
        await database.disconnect()
    if problem is not None:
        fail(problem)


@command(name=f"{GROUP} dags cancel")
async def dag_cancel(
    options: JobsOptions,
    dag_id: DagRunId,
    reason: Reason = None,
    output_json: JsonFlag = False,
) -> None:
    """Cancel a DAG run: every live job of it and of its child runs

    Queued and waiting jobs are cancelled; a running one is asked to stop.
    """
    database, api = await get_api(options)
    problem: str | None = None
    try:
        outcome = await api.cancel_dag_run(dag_id, actor=CLI_ACTOR, reason=reason)
        if output_json:
            echo_json(outcome.to_json())
        elif outcome.reached:
            print_success(
                f"✓ DAG run {dag_id}: {outcome.reached} live job(s) cancelled or "
                f"asked to stop; the run is {outcome.run_state.value}"
            )
        else:
            print_warning(f"DAG run {dag_id} has no live job to cancel")
    except LookupError as e:
        problem = str(e)
    finally:
        await database.disconnect()
    if problem is not None:
        fail(problem)


@command(name=f"{GROUP} dags runs")
async def dag_runs(
    options: JobsOptions,
    name: Annotated[str | None, Option("Only this DAG's runs")] = None,
    state: Annotated[
        Literal["queued", "running", "finished", "failed", "cancelled"] | None,
        Option("Only runs in this state"),
    ] = None,
    limit: Annotated[PageLimit, Option("Max results", short="l")] = 50,
    output_json: JsonFlag = False,
) -> None:
    """List DAG runs, newest first, with their stored state"""
    database, api = await get_api(options)
    try:
        runs = await api.list_dag_runs(
            name, None if state is None else DagRunState(state), limit=limit
        )
        if output_json:
            echo_json([r.to_json() for r in runs])
            return
        if not runs:
            print_warning("No DAG runs found")
            return
        rows = []
        for d in runs:
            label = d.name[:30] if d.name else f"DAG-{d.dag_id}"
            logical = d.logical_at.strftime("%Y-%m-%d %H:%M") if d.logical_at else "-"
            rows.append(
                [
                    str(d.dag_id),
                    label,
                    _run_state(d.state),
                    logical,
                    f"{_dag_completion_pct(d):.0f}%",
                    f"{d.finished_jobs}/{d.total_jobs}",
                    d.created_at.strftime("%Y-%m-%d %H:%M"),
                ]
            )
        print_table(
            ["ID", "DAG", "State", "Logical Date", "Progress", "Jobs", "Created"], rows
        )
        echo(f"\nShowing {len(runs)} run(s). Use --limit for more.")
    finally:
        await database.disconnect()


@command(name=f"{GROUP} dags show")
async def dag_show(
    options: JobsOptions,
    dag_id: DagRunId,
    spec: Annotated[
        bool,
        Option(
            "Print the graph the run was built from (its recorded version), not "
            "the DAG's current one"
        ),
    ] = False,
    offset: Annotated[PageOffset, Option("Jobs of the run to skip", short="o")] = 0,
    limit: Annotated[PageLimit, Option("Jobs of the run listed", short="l")] = 100,
    output_json: JsonFlag = False,
) -> None:
    """Show a DAG run: its state, identity, interval, params and a page of its jobs"""
    database, api = await get_api(options)
    try:
        detail = await api.get_dag_run(dag_id, jobs_offset=offset, jobs_limit=limit)
        if detail is None:
            fail(f"DAG run {dag_id} not found")
        if spec:
            if detail.spec is None:
                fail(
                    f"DAG run {dag_id} is an anonymous DAGBuilder run: it records no spec"
                )
            echo_json(detail.spec)
            return
        if output_json:
            echo_json(detail.to_json())
            return
        run = detail.run
        label = run.name or f"DAG-{dag_id}"
        echo(f"\n{Colors.BOLD}DAG run: {label} (ID: {dag_id}){Colors.ENDC}")
        echo("-" * 60)
        echo(f"State:         {_run_state(run.state)}")
        if run.definition_id is not None:
            echo(f"Version:       {(run.spec_hash or '')[:12]}")
            echo(f"Trigger:       {run.trigger}")
            echo(f"Logical at:    {run.logical_at}")
            echo(f"Interval:      {run.interval_start} .. {run.interval_end}")
            echo(f"Params:        {json_text(dict(run.params))}")
        if run.parent_dag_id is not None or run.parent_job_id is not None:
            echo(
                f"Parent run:    {run.parent_dag_id or 'reaped'} (started by its "
                f"job {run.parent_job_id})"
            )
        echo(f"Created:       {run.created_at}")
        echo(f"Finished:      {run.finished_at or 'Not yet'}")
        echo(f"Progress:      {_dag_completion_pct(run):.1f}%")
        echo(
            f"Jobs:          {run.total_jobs} total, {run.finished_jobs} "
            f"finished, {run.pending_jobs} pending, {run.dead_lettered_jobs} "
            f"dead-lettered, {run.cancelled_jobs} cancelled, "
            f"{run.skipped_jobs} skipped"
        )
        if detail.jobs:
            shown = f"{offset + 1}-{offset + len(detail.jobs)} of {run.total_jobs}"
            echo(f"\n{Colors.BOLD}Jobs ({shown}):{Colors.ENDC}")
            print_table(
                ["Job ID", "Node", "State", "Rule", "Job", "Waits On"],
                [
                    [
                        str(job.job_id),
                        _node_label(job),
                        job.state
                        + (" (upstream failed)" if job.upstream_failed else ""),
                        job.trigger_rule or "all_finished",
                        job.job_name[:30],
                        ", ".join(str(d) for d in job.depends_on) or "-",
                    ]
                    for job in detail.jobs
                ],
            )
        if detail.child_runs:
            echo(f"\n{Colors.BOLD}Child runs:{Colors.ENDC}")
            print_table(
                ["Run ID", "DAG", "State", "Started By Job"],
                [
                    [
                        str(child.dag_id),
                        child.name or "-",
                        _run_state(child.state),
                        str(child.parent_job_id),
                    ]
                    for child in detail.child_runs
                ],
            )
    finally:
        await database.disconnect()


@command(name=f"{GROUP} dags visualize")
async def dag_visualize(
    options: JobsOptions, dag_id: DagRunId, output_json: JsonFlag = False
) -> None:
    """Visualize a DAG run's structure (ASCII art)

    The rendering is levels of a topological sort over the run's dependency
    edges (jorb_dependency), not a diagram language, so --json emits the same
    levels as data: {dag_id, name, levels: [[{job_id, node, job_name,
    depends_on}]]}.
    """
    database, api = await get_api(options)
    try:
        # The whole graph or nothing: a drawing of part of a run would read
        # as the run.
        detail = await api.get_dag_run(dag_id, jobs_limit=max_limit())
        if detail is None or not detail.jobs:
            fail(f"DAG {dag_id} not found or has no jobs")
        if detail.run.total_jobs > len(detail.jobs):
            fail(
                f"DAG run {dag_id} has {detail.run.total_jobs} jobs; visualize draws "
                f"at most {max_limit()} (REQUEST_MAX_LIMIT) -- page them with "
                f"`dags show {dag_id} --offset N`"
            )
        dep_map = {job.job_id: job for job in detail.jobs}
        try:
            # Levels by job id within each (graphorder.levels; ids in order).
            levels = graphorder.levels(
                {job_id: list(dep_map[job_id].depends_on) for job_id in sorted(dep_map)}
            )
        except GraphCycle as found:
            # A cyclic run can never run. Rendering the acyclic part and
            # exiting 0 would tell a script it is fine, so name the jobs that
            # cannot be placed and fail.
            stuck = ", ".join(str(job_id) for job_id in found.unplaced)
            fail(
                "Cycle detected in DAG: these jobs depend on each "
                f"other and can never run: {stuck}"
            )

        if output_json:
            echo_json(
                {
                    "dag_id": dag_id,
                    "name": detail.run.name,
                    "levels": [
                        [
                            {
                                "job_id": job_id,
                                "node": dep_map[job_id].dag_node,
                                "job_name": dep_map[job_id].job_name,
                                "depends_on": list(dep_map[job_id].depends_on),
                            }
                            for job_id in level
                        ]
                        for level in levels
                    ],
                }
            )
            return

        echo(f"\n{Colors.BOLD}DAG: {detail.run.name or f'DAG-{dag_id}'}{Colors.ENDC}")
        echo("=" * 60)
        echo()
        for level_num, level in enumerate(levels):
            echo(f"{Colors.BOLD}Level {level_num}:{Colors.ENDC}")
            for job_id in level:
                job = dep_map[job_id]
                deps = ", ".join(str(d) for d in job.depends_on) or "none"
                node = f" [{job.dag_node}]" if job.dag_node else ""
                echo(f"  • Job {job_id}{node}: {job.job_name}")
                echo(f"    Depends on: {deps}")
            echo()
        echo(f"Total: {len(levels)} level(s), {len(dep_map)} job(s)")
    finally:
        await database.disconnect()


# =========================================================================
# Job Statistics Commands
# =========================================================================


@command(name=f"{GROUP} jobs retry-stats")
async def jobs_retry_stats(
    options: JobsOptions,
    queue: QueueFilter = None,
    since_hours: SinceHours = 24,
    output_json: JsonFlag = False,
) -> None:
    """Show retry statistics from the jorb_history audit trail

    An attempt is a 'running' event in jorb_history; jobs with more than
    one attempt were retried (retries requeue the same row).
    """

    database = await open_cli_database(options)
    try:
        # Build WHERE clause over the joined job rows
        where_clauses = ["a.attempts > 1"]
        params: list = []

        if since_hours:
            params.append(timedelta(hours=since_hours))
            where_clauses.append(f"j.created_at > now() - ${len(params)}::interval")

        if queue:
            params.append(queue)
            where_clauses.append(f"j.queue = ${len(params)}")

        where_str = " AND ".join(where_clauses)
        attempts_cte = """
            WITH a AS (
                SELECT job_id, COUNT(*) AS attempts
                FROM jorb_history
                WHERE event = 'running'
                GROUP BY job_id
            )
        """

        # Aggregate retried jobs by job class
        stats = await database.query(
            f"""
            {attempts_cte}
            SELECT
                j.job_name,
                COUNT(*) as job_count,
                AVG(a.attempts) as avg_attempts,
                MAX(a.attempts) as most_attempts,
                COUNT(*) FILTER (WHERE j.state = 'finished')
                    as eventually_finished,
                COUNT(*) FILTER (WHERE j.state = 'dead_lettered')
                    as dead_lettered
            FROM jorb j
            JOIN a ON a.job_id = j.id
            WHERE {where_str}
            GROUP BY j.job_name
            ORDER BY job_count DESC
        """,
            *params,
        )

        # Most retried individual jobs
        top_retries = await database.query(
            f"""
            {attempts_cte}
            SELECT
                j.id, j.job_name, j.queue, j.state, j.error_count,
                a.attempts,
                SUBSTRING(j.error_message, 1, 60) as error_preview
            FROM jorb j
            JOIN a ON a.job_id = j.id
            WHERE {where_str}
            ORDER BY a.attempts DESC
            LIMIT 10
        """,
            *params,
        )

        if output_json:
            result = {
                "stats_by_job_name": [dict(s) for s in stats],
                "top_retries": [dict(j) for j in top_retries],
            }
            echo_json(result)
        else:
            echo(f"\n{Colors.BOLD}Retry Statistics (last {since_hours}h){Colors.ENDC}")
            if queue:
                echo(f"Queue: {queue}")
            echo("-" * 60)

            if stats:
                echo(f"\n{Colors.BOLD}Retried Jobs by Class:{Colors.ENDC}")
                headers = [
                    "Job Class",
                    "Jobs",
                    "Avg Attempts",
                    "Most",
                    "Finished",
                    "Dead-lettered",
                ]
                rows = []
                for s in stats:
                    rows.append(
                        [
                            s["job_name"],
                            str(s["job_count"]),
                            f"{s['avg_attempts']:.1f}",
                            str(s["most_attempts"]),
                            str(s["eventually_finished"]),
                            str(s["dead_lettered"]),
                        ]
                    )
                print_table(headers, rows)
            else:
                print_warning("No retried jobs found")

            if top_retries:
                echo(f"\n{Colors.BOLD}Top Retried Jobs:{Colors.ENDC}")
                for job in top_retries:
                    state_icon = {
                        "finished": f"{Colors.OKGREEN}✓{Colors.ENDC}",
                        "dead_lettered": f"{Colors.FAIL}✗{Colors.ENDC}",
                    }.get(job["state"], job["state"])

                    echo(f"\nJob {job['id']} {state_icon} - {job['job_name']}")
                    echo(f"  Attempts: {job['attempts']}")
                    echo(f"  Errors:   {job['error_count']}")
                    if job["error_preview"]:
                        echo(f"  Error: {job['error_preview']}...")

    finally:
        await database.disconnect()


@command(name=f"{GROUP} jobs timeout-stats")
async def jobs_timeout_stats(
    options: JobsOptions,
    queue: QueueFilter = None,
    since_hours: SinceHours = 24,
    output_json: JsonFlag = False,
) -> None:
    """Show timeout statistics (from jorb.timeout_at/state)"""

    database = await open_cli_database(options)
    try:
        # Build WHERE clause (positional params numbered as appended;
        # the driver binds intervals from timedelta, never from a string)
        where_clauses = ["timeout_seconds IS NOT NULL"]
        params: list[Any] = []

        if since_hours:
            params.append(timedelta(hours=since_hours))
            where_clauses.append(f"created_at > now() - ${len(params)}::interval")

        if queue:
            params.append(queue)
            where_clauses.append(f"queue = ${len(params)}")

        where_str = " AND ".join(where_clauses)

        # Get timeout statistics
        stats = await database.query_one(
            f"""
            SELECT
                COUNT(*) as total_with_timeout,
                COUNT(*) FILTER (WHERE state = 'finished') as finished,
                COUNT(*) FILTER (WHERE state = 'dead_lettered' AND
                                 error_message LIKE '%imeout%') as timed_out,
                COUNT(*) FILTER (WHERE state = 'running' AND
                                 timeout_at < NOW()) as currently_timed_out,
                AVG(timeout_seconds) as avg_timeout_seconds
            FROM jorb
            WHERE {where_str}
        """,
            *params,
        )

        # Running jobs past their deadline (plain query over
        # timeout_at/state; the old jorb_timeout_violations view is gone)
        violations = await database.query("""
            SELECT
                id, job_name, queue, timeout_at,
                timeout_seconds,
                on_timeout
            FROM jorb
            WHERE state = 'running'
              AND timeout_at IS NOT NULL
              AND timeout_at < now()
            ORDER BY timeout_at
            LIMIT 20
        """)

        # Get jobs that timed out
        timed_out_jobs = await database.query(
            f"""
            SELECT
                id, job_name, queue, error_count,
                timeout_seconds as timeout_config,
                on_timeout,
                SUBSTRING(error_message, 1, 60) as error_preview
            FROM jorb
            WHERE {where_str}
              AND state = 'dead_lettered'
              AND error_message LIKE '%imeout%'
            ORDER BY created_at DESC
            LIMIT 10
        """,
            *params,
        )

        if output_json:
            result = {
                "summary": dict(stats) if stats else {},
                "current_violations": [dict(v) for v in violations],
                "recent_timeouts": [dict(j) for j in timed_out_jobs],
            }
            echo_json(result)
        else:
            echo(
                f"\n{Colors.BOLD}Timeout Statistics (last {since_hours}h){Colors.ENDC}"
            )
            if queue:
                echo(f"Queue: {queue}")
            echo("-" * 60)

            if stats and stats["total_with_timeout"]:
                echo(f"\nJobs with timeout config: {stats['total_with_timeout']}")
                echo(f"Finished:                 {stats['finished']}")
                echo(f"Timed out (dead-lettered): {stats['timed_out']}")
                avg = stats["avg_timeout_seconds"]
                if avg is not None:
                    echo(f"Avg timeout setting:      {avg:.0f}s")

                if stats["currently_timed_out"] and stats["currently_timed_out"] > 0:
                    print_warning(
                        f"\n⚠️  Currently timed out:    {stats['currently_timed_out']}"
                    )
            else:
                print_warning("No timeout data found")

            if violations:
                print_warning(
                    f"\n{Colors.BOLD}Current Timeout Violations:{Colors.ENDC}"
                )
                for v in violations:
                    echo(f"\nJob {v['id']} - {v['job_name']}")
                    echo(f"  Timeout at: {v['timeout_at']}")
                    echo(
                        f"  Config: {v['timeout_seconds']}s, Action: {v['on_timeout']}"
                    )

            if timed_out_jobs:
                echo(f"\n{Colors.BOLD}Recently Timed Out Jobs:{Colors.ENDC}")
                for job in timed_out_jobs:
                    echo(f"\nJob {job['id']} - {job['job_name']}")
                    echo(f"  Timeout: {job['timeout_config']}s")
                    echo(f"  Action: {job['on_timeout']}")
                    echo(f"  Retries: {job['error_count']}")
                    if job["error_preview"]:
                        echo(f"  Error: {job['error_preview']}...")

    finally:
        await database.disconnect()


# =========================================================================
# Doctor (health checks)
# =========================================================================


@command(name=f"{GROUP} doctor")
def doctor(
    options: JobsOptions,
    max_depth: Annotated[
        int, Option("WARN when a queue's runnable backlog exceeds this many jobs")
    ] = DEFAULT_MAX_DEPTH,
    max_age_seconds: Annotated[
        int,
        Option(
            "WARN when a queue's oldest runnable job is older than this many seconds"
        ),
    ] = DEFAULT_MAX_AGE_SECONDS,
    output_json: Annotated[
        bool, Option("The platform's JSON report", name="json")
    ] = False,
    output_ci: Annotated[
        bool, Option("The platform's plain CI report", name="ci")
    ] = False,
) -> int:
    """Run the job platform's health checks (exit 1 on any FAIL)

    The platform doctor scoped to its `jobs` category -- exactly
    `hyper doctor --category jobs --opt jobs.config=FILE --opt
    jobs.max_depth=N --opt jobs.max_age_seconds=S`, with this command's
    --config, --database and backlog thresholds. `hyper doctor --list
    --category jobs` lists the checks it runs and what each one asks. What
    this alias adds is a refusal: with no database configured it exits 1
    rather than reporting every check that reads one as skipped.

    The report is the platform's (--json and --ci are its formats); the exit
    code is its CI gate's: 1 when any check FAILs, 0 when every check passed,
    warned or skipped -- in every format.
    """
    # A plain function, not a coroutine: the platform doctor's checks run
    # their own event loops, so the dispatcher runs this with none.
    # The database is resolved the way every ``hyper jobs`` verb resolves it. A run
    # with none would SKIP every check that reads one and exit 0 -- a job
    # platform's health check reporting green with no job database -- so the
    # command refuses, as open_cli_database does. A config file that cannot
    # be used is not this refusal: the database is then resolved without it,
    # and the doctor's jobs/config check reports the file by name.
    try:
        url = options.jobs_database_url()
    except ConfigError:
        url = db.jobs_database_url(options.database)
    if not url:
        fail(
            "No database configured",
            db.NO_JOBS_DATABASE_HINT,
            problem=ConfigProblem,
        )
    output_format = "json" if output_json else ("ci" if output_ci else "terminal")
    report = run_scoped(
        DoctorOptions(
            config_path=options.config_path,
            config_named=options.config_named,
            max_depth=max_depth,
            max_age_seconds=max_age_seconds,
        ),
        database_url=url,
        output_format=output_format,
    )
    return 1 if report.total_failed else 0


# =========================================================================
# Database Schema Commands
# =========================================================================


command_group(f"{GROUP} db", help="Manage the database schema (setup / status)")


#: How many differences `db setup` names when the schema still differs.
DB_SETUP_NAMED = 10


@command(name=f"{GROUP} db setup")
async def db_setup(options: JobsOptions) -> None:
    """Build the schema the models declare, or bring this one to it

    Exactly what `hyper setup --app services.pyjobby.app:app` does to
    the job engine's tables, on this command's database: creates what is missing,
    repairs a table that is not its model's, and brings every declared
    function, trigger and view to its declaration. Running it again changes
    nothing, so it belongs in every deploy.
    """

    database = await open_cli_database(options)
    try:
        # Asked before any statement runs: the install attempts every
        # table and reports each failure, so a role without CREATE would
        # otherwise read as twelve failed tables rather than one missing
        # grant.
        if (
            await database.query_val(
                "SELECT has_schema_privilege(current_schema(), 'CREATE')"
            )
            is False
        ):
            target = await database.query_val("SELECT current_schema()")
            fail(
                f"Not permitted to install the schema: permission denied "
                f"for schema {target}",
                "The connecting role needs CREATE on the target schema.",
            )
        try:
            report = await schema.install(database)
        except DatabaseError as e:
            if e.sqlstate == INSUFFICIENT_PRIVILEGE:
                fail(
                    e.operator_message("Not permitted to install the schema"),
                    "The connecting role needs CREATE on the target schema.",
                )
            fail(
                e.operator_message("Schema setup failed"),
                "Fix the cause and run it again: it changes only what is "
                "not as declared. `hyper jobs db status` lists what differs.",
            )
        except (SchemaSetupFailed, SchemaRepairRefused, DdlLockTimeout) as e:
            fail(
                f"Schema setup refused: {e}",
                "`hyper jobs db status` lists every difference from the models.",
            )
        # Asked again after the install, so this command can never say
        # "set up" about a schema `doctor` would FAIL.
        state = await schema.status(database)
        if not state.complete:
            problems = state.problems()
            for line in problems[:DB_SETUP_NAMED]:
                print_error(f"  {line}")
            if len(problems) > DB_SETUP_NAMED:
                print_error(f"  ... and {len(problems) - DB_SETUP_NAMED} more")
            fail(
                f"The schema still differs from the models in "
                f"{len(problems)} place(s) (listed above)."
            )
        print_success(
            f"Schema set up as the models declare it: {len(report.tables)} "
            f"table(s), {report.functions} function(s), {report.triggers} "
            f"trigger(s), {report.views} view(s)"
        )
    finally:
        await database.disconnect()


@command(name=f"{GROUP} db status")
async def db_status(options: JobsOptions, output_json: JsonFlag = False) -> int:
    """Show how the schema differs from the models

    Read-only: what `hyper jobs db setup` would change, and exit 1 unless
    it would change nothing. With --json, schema.status() itself (complete,
    missing_tables, table_drift, object_drift), for a deploy gate to read.
    """
    database = await open_cli_database(options)
    try:
        state = await schema.status(database)
    finally:
        await database.disconnect()
    if output_json:
        echo_json(state.to_json())
    elif state.complete:
        echo(
            f"Schema: as the models declare it ({len(schema.TABLES)} tables, "
            f"{len(schema.FUNCTIONS)} functions, {len(schema.TRIGGERS)} triggers)"
        )
    elif state.absent:
        echo(f"Schema: not installed ({schema.SETUP_REMEDY})")
    else:
        problems = state.problems()
        echo(f"Schema: {len(problems)} difference(s) from the models ({state.remedy})")
        for line in problems:
            echo(f"  {line}")
    return 0 if state.complete else 1
