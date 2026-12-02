"""Retry options: one set, one resolution order, whichever path enqueued the job.

The five retry options (``retry_strategies.RETRY_OPTIONS``) are named by an
enqueue, a DAG node, a DAG's ``node_defaults`` or a Job class's settings, and
resolve, for every option, as: the enqueue's / node's own > the DAG's
node_defaults > the class's declared setting > the worker's ``--max-attempts``
/ the engine default. The worker resolves them (a column the enqueue did not
name is NULL until then) and stamps what it resolved on the row as the attempt
starts, so the monitor retries under the same policy.

- a class's declared budget and backoff hold for a job enqueued BY NAME (the
  enqueue writes NULL: nothing class-derived is decided at the enqueuer), and
  an enqueue's own value wins over them;
- the worker's default applies when neither the enqueue nor the class names
  one;
- a DAG node carries ``retry_backoff`` and ``max_retry_delay_seconds`` (the
  enqueue's option set) to its run's job;
- ``@dag(node_defaults=...)`` reaches every node, a node's own option wins, a
  class setting fills what neither names, an unknown key or a value that is
  no policy is refused by name, and a changed default changes the spec hash;
- a class setting that is no policy is refused by name when the class is
  defined.
"""

from __future__ import annotations

import pytest
from hyperdjango.database import Database
from hyperdjango.jobs import Job, JobClient, JobFailedError, dag, job
from hyperdjango.jobs.enqueue_rules import DEFAULT_PRIORITY_CEILING
from hyperdjango.jobs.pj import Worker
from hyperdjango.jobs.retry_strategies import (
    NO_RETRY_POLICY,
    RETRY_OPTIONS,
    check_retry_policy,
    resolve_retry_columns,
)
from hyperdjango.jobs.testing import run_dag_inline, run_inline

#: The retry columns of one job, in RETRY_OPTIONS order.
RETRY_COLUMNS_SQL = f"SELECT {', '.join(RETRY_OPTIONS)} FROM jorb WHERE id = $1"

#: A queue's jobs that are not terminal yet, for the hand-driven worker.
LIVE_SQL = (
    "SELECT id, state FROM jorb WHERE queue = $1 "
    "AND state NOT IN ('finished', 'dead_lettered', 'cancelled', 'skipped')"
)


@job(name="rr_budgeted")
class Budgeted(Job):
    """Declares its whole retry policy; always fails."""

    max_attempts = 3
    retry_strategy = "fixed"
    retry_delay_seconds = 0
    max_retry_delay_seconds = 30.0
    retry_backoff = 3.0

    async def task(self) -> None:
        raise RuntimeError(f"attempt {self.job['attempts']} fails")


@job(name="rr_no_budget")
class NoBudget(Job):
    """Declares no budget (only a delay of 0, so its retries are due at
    once); always fails."""

    retry_delay_seconds = 0

    async def task(self) -> None:
        raise RuntimeError("fails")


@job(name="rr_plain")
async def plain() -> None:
    raise RuntimeError("fails")


@job(name="rr_ok")
async def ok() -> str:
    return "ok"


@job(name="rr_declares")
class Declares(Job):
    retry_backoff = 4.0
    max_retry_delay_seconds = 60.0

    async def task(self) -> str:
        return "ok"


#: One retry column's value as read back (NULL: None).
type RetryValue = str | int | float | None


async def _columns(database: Database, job_id: int) -> tuple[RetryValue, ...]:
    row = await database.query_one(RETRY_COLUMNS_SQL, job_id)
    return tuple(
        str(row[name])
        if name == "retry_strategy" and row[name] is not None
        else row[name]
        for name in RETRY_OPTIONS
    )


async def _drive(database: Database, queue: str, max_attempts: int) -> None:
    """Run every job of ``queue`` to its end with ONE worker whose
    ``--max-attempts`` is ``max_attempts`` (every retry here is due at once)."""
    worker = Worker(
        database_url=database.url,
        qname=queue,
        capabilities=(),
        fleet_index=0,
        database=database,
        priority_ceiling=DEFAULT_PRIORITY_CEILING,
        max_attempts=max_attempts,
    )
    try:
        for _ in range(20):
            if not await database.query(LIVE_SQL, queue):
                return
            assert await worker.run_once(), "a job of the queue was not claimable"
        raise AssertionError(f"queue {queue} did not settle in 20 attempts")
    finally:
        worker.close_job_threads()


async def test_a_class_policy_holds_for_an_enqueue_by_name(
    database: Database, unique_queue: str
):
    client = JobClient(database)
    job_id = await client.enqueue("rr_budgeted", queue=unique_queue, after_commit=False)
    # The enqueue named nothing and decided nothing: every column NULL.
    assert await _columns(database, job_id) == (None,) * len(RETRY_OPTIONS)

    await _drive(database, unique_queue, max_attempts=10)

    row = await database.query_one(
        "SELECT state, attempts FROM jorb WHERE id = $1", job_id
    )
    # the class's three attempts, not the worker's ten
    assert (row["state"], row["attempts"]) == ("dead_lettered", 3)
    # what the worker resolved, stamped for the monitor
    assert await _columns(database, job_id) == ("fixed", 3, 0.0, 30.0, 3.0)


async def test_an_enqueue_names_its_own_value_over_the_class(
    database: Database, unique_queue: str
):
    client = JobClient(database)
    job_id = await client.enqueue(
        "rr_budgeted",
        queue=unique_queue,
        max_attempts=1,
        retry_backoff=1.5,
        after_commit=False,
    )
    assert await _columns(database, job_id) == (None, 1, None, None, 1.5)

    await _drive(database, unique_queue, max_attempts=10)

    row = await database.query_one(
        "SELECT state, attempts FROM jorb WHERE id = $1", job_id
    )
    assert (row["state"], row["attempts"]) == ("dead_lettered", 1)
    # its own two, the class's other three
    assert await _columns(database, job_id) == ("fixed", 1, 0.0, 30.0, 1.5)


async def test_the_worker_default_applies_when_nothing_names_one(
    database: Database, unique_queue: str
):
    client = JobClient(database)
    job_id = await client.enqueue(
        "rr_no_budget", queue=unique_queue, after_commit=False
    )
    await _drive(database, unique_queue, max_attempts=2)
    row = await database.query_one(
        "SELECT state, attempts FROM jorb WHERE id = $1", job_id
    )
    assert (row["state"], row["attempts"]) == ("dead_lettered", 2)
    assert await _columns(database, job_id) == ("exponential", 2, 0.0, 3600.0, 2.0)


async def test_the_inline_runner_resolves_in_the_same_order(database: Database):
    # nothing names a budget: the inline worker's (one attempt)
    with pytest.raises(JobFailedError):
        await run_inline(plain, using=database)
    (job_id,) = [
        row["id"]
        for row in await database.query(
            "SELECT id FROM jorb WHERE job_name = 'rr_plain'"
        )
    ]
    assert await _columns(database, job_id) == ("exponential", 1, 1.0, 3600.0, 2.0)

    # the class's three
    with pytest.raises(JobFailedError, match="attempt 3 fails"):
        await run_inline(Budgeted, using=database)
    # the call's own two, over the class's
    with pytest.raises(JobFailedError, match="attempt 2 fails"):
        await run_inline(Budgeted, using=database, max_attempts=2)


def test_the_order_is_one_function():
    declared = check_retry_policy(None, 30, 3, max_attempts=3)
    row: dict[str, RetryValue] = {"max_attempts": None, "retry_backoff": 1.5}
    assert resolve_retry_columns(row, declared, 10)
    assert row == {
        "retry_strategy": "exponential",  # engine default
        "max_attempts": 3,  # class over worker
        "retry_delay_seconds": 1.0,  # engine default
        "max_retry_delay_seconds": 30.0,  # class
        "retry_backoff": 1.5,  # the row's own
    }
    # a resolved row fills nothing (the worker then stamps nothing)
    assert not resolve_retry_columns(row, NO_RETRY_POLICY, 10)
    worker_default: dict[str, RetryValue] = {}
    resolve_retry_columns(worker_default, NO_RETRY_POLICY, 7)
    assert worker_default["max_attempts"] == 7


def test_a_class_setting_that_is_no_policy_is_refused_by_name():
    with pytest.raises(ValueError, match=r"Shrinking: retry_backoff must be"):

        class Shrinking(Job):
            retry_backoff = 0.5

    with pytest.raises(ValueError, match=r"Typo: retry_strategy must be one of"):

        class Typo(Job):
            retry_strategy = "exponentail"

    with pytest.raises(TypeError, match=r"Fractional: max_attempts is a whole"):

        class Fractional(Job):
            max_attempts = 2.5  # type: ignore[assignment]


@dag(name="rr.node_options")
def node_options() -> None:
    plain.node(max_attempts=1, retry_backoff=3.0, max_retry_delay_seconds=7.5)


async def test_a_node_carries_backoff_and_max_retry_delay_to_its_job(
    database: Database,
):
    run = await run_dag_inline(node_options, using=database)
    (job_id,) = [
        row["id"]
        for row in await database.query(
            "SELECT id FROM jorb WHERE dag_id = $1", run.dag_id
        )
    ]
    assert await _columns(database, job_id) == ("exponential", 1, 1.0, 7.5, 3.0)


@dag(
    name="rr.defaults",
    node_defaults={"max_attempts": 4, "retry_delay_seconds": 0.5, "retry_backoff": 1.5},
)
def with_defaults() -> None:
    ok.node(node_name="plain")
    ok.node(node_name="own", max_attempts=2, max_retry_delay_seconds=7.5)
    Declares.node(node_name="declares")


async def test_node_defaults_reach_every_node_under_its_own(database: Database):
    options = {node.name: dict(node.options) for node in with_defaults.spec.nodes}
    assert options == {
        "plain": {"max_attempts": 4, "retry_delay_seconds": 0.5, "retry_backoff": 1.5},
        "own": {
            "max_attempts": 2,
            "retry_delay_seconds": 0.5,
            "retry_backoff": 1.5,
            "max_retry_delay_seconds": 7.5,
        },
        "declares": {
            "max_attempts": 4,
            "retry_delay_seconds": 0.5,
            "retry_backoff": 1.5,
        },
    }

    run = await run_dag_inline(with_defaults, using=database)
    jobs = {
        row["dag_node"]: row["id"]
        for row in await database.query(
            "SELECT id, dag_node FROM jorb WHERE dag_id = $1", run.dag_id
        )
    }
    assert await _columns(database, jobs["plain"]) == (
        "exponential",
        4,
        0.5,
        3600.0,
        1.5,
    )
    assert await _columns(database, jobs["own"]) == ("exponential", 2, 0.5, 7.5, 1.5)
    # the defaults over the class; the class where neither names one
    assert await _columns(database, jobs["declares"]) == (
        "exponential",
        4,
        0.5,
        60.0,
        1.5,
    )


def test_node_defaults_are_refused_by_name_and_change_the_spec_hash():
    with pytest.raises(ValueError, match=r"node_defaults: \['bogus'\] are not DAG"):

        @dag(name="rr.bogus_default", node_defaults={"bogus": 1})
        def bogus() -> None:
            ok.node()

    with pytest.raises(ValueError, match=r"node_defaults: retry_backoff must be"):

        @dag(name="rr.shrinking_default", node_defaults={"retry_backoff": 0.5})
        def shrinking() -> None:
            ok.node()

    with pytest.raises(ValueError, match=r"rr_ok.node\(\): retry_strategy must be"):

        @dag(name="rr.typo_node")
        def typo() -> None:
            ok.node(retry_strategy="exponentail")

    @dag(name="rr.hash_none")
    def none() -> None:
        ok.node()

    @dag(name="rr.hash_two", node_defaults={"max_attempts": 2})
    def two() -> None:
        ok.node()

    @dag(name="rr.hash_three", node_defaults={"max_attempts": 3})
    def three() -> None:
        ok.node()

    @dag(name="rr.hash_two_again", node_defaults={"max_attempts": 2})
    def two_again() -> None:
        ok.node()

    assert len({none.spec_hash, two.spec_hash, three.spec_hash}) == 3
    # the same graph with the same defaults is the same version
    assert two_again.spec_hash == two.spec_hash
