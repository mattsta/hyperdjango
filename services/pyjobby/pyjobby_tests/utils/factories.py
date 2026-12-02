"""
Factory functions for creating test data.

Provides helpers for creating jobs, workers, and test scenarios.
"""

import secrets
from datetime import UTC, datetime
from typing import Any

from hyperdjango.database import Database


def make_job_kwargs(
    job_name: str = "test.TestJob",
    kwargs: dict[str, Any] | None = None,
    queue: str = "test_queue",
    priority: int = 100,
    state: str = "queued",
    run_at: datetime | None = None,
    uid: int | None = None,
    run_group: int | None = None,
    waitfor_job: int | None = None,
    waitfor_group: int | None = None,
    capability: str | None = None,
    pending_key: str | None = None,
    admin_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Create parameters for inserting a job into the database.

    Args:
        job_name: Python class path for the job
        kwargs: Job arguments (will be JSON encoded)
        queue: Queue name
        priority: Priority (lower = higher priority)
        state: Initial job state
        run_at: Minimum start time
        uid: User ID
        run_group: Group ID for this job
        waitfor_job: Job ID this job depends on
        waitfor_group: Group ID this job waits for
        capability: Required capability
        pending_key: Unique key for singleton scheduling
        admin_data: Admin metadata

    Returns:
        dict: Parameters ready for INSERT statement
    """
    if kwargs is None:
        kwargs = {}

    if admin_data is None:
        # schema v1: jsonb columns are NOT NULL (defaults '{}'); never
        # insert explicit NULL
        admin_data = {}

    if run_at is None:
        # schema v1: all timestamps are timestamptz — always aware UTC
        run_at = datetime.now(UTC)

    return {
        "job_name": job_name,
        "kwargs": kwargs,  # a dict binds as jsonb (pg.zig)
        "queue": queue,
        "priority": priority,
        "state": state,
        "run_at": run_at,
        "uid": uid,
        "run_group": run_group,
        "waitfor_job": waitfor_job,
        "waitfor_group": waitfor_group,
        "capability": capability,
        "pending_key": pending_key,
        "admin_data": admin_data,  # a dict binds as jsonb (pg.zig)
    }


async def create_job(
    database: Database,
    job_name: str = "test.TestJob",
    kwargs: dict[str, Any] | None = None,
    policy: dict[str, str | int | bool] | None = None,
    **options,
) -> int:
    """
    Insert a job into the database and return its ID.

    Args:
        database: the platform Database
        job_name: Python class path for the job
        kwargs: Job arguments
        policy: the retry / timeout / result columns to set, by name (see
            _POLICY_COLUMNS); a column left out takes the table default
        **options: Additional job parameters (see make_job_kwargs)

    Returns:
        int: Created job ID
    """
    params = make_job_kwargs(job_name=job_name, kwargs=kwargs, **options)
    columns = _policy_columns(policy)
    names = [*params, *columns]
    placeholders = ", ".join(f"${n}" for n in range(1, len(names) + 1))
    job_id = await database.query_val(
        f"INSERT INTO jorb ({', '.join(names)}) VALUES ({placeholders}) RETURNING id",
        *params.values(),
        *columns.values(),
    )

    return job_id


async def create_job_batch(
    database: Database,
    count: int,
    job_name: str = "test.TestJob",
    queue: str = "test_queue",
    **options,
) -> list[int]:
    """
    Create multiple jobs at once.

    Args:
        database: the platform Database
        count: Number of jobs to create
        job_name: Python class path for the job
        queue: Queue name
        **options: Additional job parameters

    Returns:
        list[int]: List of created job IDs
    """
    job_ids = []
    for i in range(count):
        job_id = await create_job(
            database,
            job_name=job_name,
            kwargs={"batch_index": i},
            queue=queue,
            **options,
        )
        job_ids.append(job_id)

    return job_ids


async def create_dependency_chain(
    database: Database, depth: int, queue: str = "test_queue"
) -> list[int]:
    """
    Create a chain of dependent jobs.

    Example with depth=3:
        Job 1 (queued) → Job 2 (waiting) → Job 3 (waiting)

    Args:
        database: the platform Database
        depth: Length of dependency chain
        queue: Queue name

    Returns:
        list[int]: Job IDs in order [parent, child1, child2, ...]
    """
    job_ids = []

    # Create first job (no dependency)
    job_id = await create_job(
        database,
        job_name="test.TestJob",
        kwargs={"chain_index": 0},
        queue=queue,
        state="queued",
    )
    job_ids.append(job_id)

    # Create dependent jobs
    for i in range(1, depth):
        job_id = await create_job(
            database,
            job_name="test.TestJob",
            kwargs={"chain_index": i},
            queue=queue,
            state="waiting",
            waitfor_job=job_ids[-1],
        )
        job_ids.append(job_id)

    return job_ids


async def create_job_group(
    database: Database,
    group_size: int,
    queue: str = "test_queue",
    run_group: int | None = None,
) -> tuple[int, list[int]]:
    """
    Create a group of jobs with the same run_group.

    Args:
        database: the platform Database
        group_size: Number of jobs in group
        queue: Queue name
        run_group: Group ID (generated if None)

    Returns:
        tuple: (run_group, [job_ids])
    """
    if run_group is None:
        run_group = secrets.randbits(63)

    job_ids = []
    for i in range(group_size):
        job_id = await create_job(
            database,
            job_name="test.TestJob",
            kwargs={"group_index": i},
            queue=queue,
            run_group=run_group,
        )
        job_ids.append(job_id)

    return run_group, job_ids


async def create_group_dependency(
    database: Database,
    parent_group_size: int,
    queue: str = "test_queue",
) -> tuple[int, list[int], int]:
    """
    Create a group of jobs and a job that waits for the entire group.

    Args:
        database: the platform Database
        parent_group_size: Number of jobs in parent group
        queue: Queue name

    Returns:
        tuple: (run_group, parent_job_ids, dependent_job_id)
    """
    # Create parent group
    run_group, parent_ids = await create_job_group(
        database,
        group_size=parent_group_size,
        queue=queue,
    )

    # Create dependent job
    dependent_id = await create_job(
        database,
        job_name="test.AggregatorJob",
        kwargs={"group_id": run_group},
        queue=queue,
        state="waiting",
        waitfor_group=run_group,
    )

    return run_group, parent_ids, dependent_id


async def get_job(database: Database, job_id: int) -> dict[str, Any] | None:
    """
    Fetch a job by ID.

    Args:
        database: the platform Database
        job_id: Job ID

    Returns:
        dict or None: Job record
    """
    return await database.query_one("SELECT * FROM jorb WHERE id = $1", job_id)


async def get_jobs_by_state(database: Database, state: str) -> list[dict[str, Any]]:
    """
    Fetch all jobs in a given state.

    Args:
        database: the platform Database
        state: Job state

    Returns:
        list[dict]: Job records
    """
    return await database.query(
        "SELECT * FROM jorb WHERE state = $1 ORDER BY id", state
    )


async def count_jobs_by_state(database: Database, state: str) -> int:
    """
    Count jobs in a given state.

    Args:
        database: the platform Database
        state: Job state

    Returns:
        int: Number of jobs
    """
    return await database.query_val("SELECT count(*) FROM jorb WHERE state = $1", state)


#: The jorb columns a raw test enqueue may set beside its class, kwargs and
#: queue: the retry, timeout and result policy every client enqueue writes.
_POLICY_COLUMNS: frozenset[str] = frozenset(
    {
        "retry_strategy",
        "max_attempts",
        "retry_delay_seconds",
        "max_retry_delay_seconds",
        "timeout_seconds",
        "on_timeout",
        "save_result",
        "use_result_from",
    }
)


def _policy_columns(
    policy: dict[str, str | int | bool] | None,
) -> dict[str, str | int | bool]:
    """A copy of ``policy``, refusing any name outside _POLICY_COLUMNS."""
    columns = dict(policy or {})
    unknown = set(columns) - _POLICY_COLUMNS
    if unknown:
        raise ValueError(
            f"a test job sets only the policy columns {sorted(_POLICY_COLUMNS)}, "
            f"got {sorted(unknown)}"
        )
    return columns


async def enqueue(
    database: Database,
    queue: str,
    job_name: str,
    kwargs: dict[str, Any] | None = None,
    policy: dict[str, str | int | bool] | None = None,
) -> int:
    """Insert one queued job of ``job_name`` on ``queue`` with a raw
    INSERT (no client, no enqueue rules); answers its id. ``policy`` sets
    the job's retry / timeout / result columns by name (see
    ``_POLICY_COLUMNS``); a column it leaves out takes the table default."""
    columns = _policy_columns(policy)
    names = ["job_name", "kwargs", "queue", *columns]
    placeholders = ", ".join(f"${n}" for n in range(1, len(names) + 1))
    job_id: int = await database.query_val(
        f"INSERT INTO jorb ({', '.join(names)}) VALUES ({placeholders}) RETURNING id",
        job_name,
        kwargs or {},
        queue,
        *columns.values(),
    )
    return job_id
