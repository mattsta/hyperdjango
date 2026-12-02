"""
Comprehensive tests for pyjobby CLI (hyper jobs).

Tests the administrative CLI commands for job, queue, worker, dead letters,
schedule, and metrics management.

Coverage Target: 80%+
"""

import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from hyperdjango.audit import CLI_ACTOR
from hyperdjango.deadletters import Refusal, Refused, RetryOutcome
from hyperdjango.jobs.admin_api import (
    AdminAPI,
    JobDeadLetters,
    QueueControlOutcome,
    ScheduleDeleted,
    ScheduleSwitched,
    Unset,
)
from hyperdjango.jobs.cli import DEFAULT_PRIORITY_CEILING, deployment_config
from hyperdjango.jobs.commandline import JobsOptions
from hyperdjango.jobs.config import JobsConfig
from hyperdjango.jobs.db import JobState
from hyperdjango.jobs.operating import (
    CancelOutcome,
    DeleteOutcome,
    ManyOutcome,
    OperatingRefused,
    RequeueOutcome,
)

from pyjobby_tests.utils.cli import jobs_cli

#: The URL the platform "resolves" for every mocked command: never connected to.
MOCK_DATABASE_URL = "postgresql://localhost:5432/test"


@contextmanager
def mock_cli_context(mock_admin_api):
    """Context manager that provides all necessary mocks for CLI testing.

    The config file declares nothing (no database_url either), the
    platform resolves a database URL nothing connects to, and the Database
    and AdminAPI built on it are mocks.
    """
    with (
        patch("hyperdjango.jobs.cli.load_deployment_config", return_value=JobsConfig()),
        patch(
            "hyperdjango.jobs.db.resolve_database_url", return_value=MOCK_DATABASE_URL
        ),
        patch("hyperdjango.jobs.cli.db.open_database", new=AsyncMock()),
        patch("hyperdjango.jobs.cli.AdminAPI", return_value=mock_admin_api),
    ):
        yield


@pytest.fixture
def mock_admin_api():
    """Create mock AdminAPI for testing CLI commands.

    Return values mirror the real AdminAPI contract: datetime fields on
    job/worker dicts are ISO-8601 strings (from .isoformat()), while
    schedule rows keep datetime objects (the CLI calls .strftime on them
    and writes them through commands.echo_json, as ISO instants).
    """
    # spec=AdminAPI: a test that mocks a method the real AdminAPI does not
    # have now fails loudly instead of passing vacuously.
    mock_api = AsyncMock(spec=AdminAPI)

    # Setup default mock return values
    mock_api.list_jobs.return_value = [
        {
            "id": 1,
            "job_name": "test.Job",
            "state": "queued",
            "queue": "default",
            "created_at": datetime.now().isoformat(),
            "priority": 100,
            "run_at": None,
        },
        {
            "id": 2,
            "job_name": "test.Job2",
            "state": "running",
            "queue": "high",
            "created_at": datetime.now().isoformat(),
            "priority": 200,
            "run_at": None,
        },
    ]

    # AdminAPI.get_job returns a JobView.to_dict(): every field of the
    # dataclass, with datetimes serialized to ISO strings.
    mock_api.get_job.return_value = {
        "id": 1,
        "state": "queued",
        "queue": "default",
        "job_name": "test.Job",
        "kwargs": {"key": "value"},
        "priority": 100,
        "run_at": datetime.now().isoformat(),
        "created_at": datetime.now().isoformat(),
        "updated_at": datetime.now().isoformat(),
        "attempts": 0,
        "error_count": 0,
        "capability": None,
        "app_version": None,
        "uid": None,
        "tags": {},
        "run_group": None,
        "waitfor_job": None,
        "waitfor_group": None,
        "pending_key": None,
        "idempotency_key": None,
        "debounce_key": None,
        "debounce_deadline_at": None,
        "lane": None,
        "worker_pid": None,
        "worker_host": None,
        "result": None,
        "error_message": None,
        "error_backtrace": None,
        "admin_data": {"note": "annotated"},
        "started_at": None,
        "finished_at": None,
        "timeout_at": None,
        "dag_id": None,
        "run_epoch": 0,
        "cancel_requested": False,
        "worker_id": None,
        "forked_from": None,
        "fork_from_step": None,
        "fork_steps_copied": None,
        "tenant_kind": None,
        "tenant_id": None,
        "tenant_hierarchy": [],
        "tenant_slug": "",
        "trace": None,
        "idempotent": True,
        "save_result": True,
        "use_result_from": None,
        "retry_strategy": "exponential",
        "max_attempts": 10,
        "retry_delay_seconds": 1,
        "max_retry_delay_seconds": 3600,
        "timeout_seconds": 60,
        "on_timeout": "retry",
    }
    # the lineage lookup `jobs inspect` makes alongside get_job
    mock_api.list_forks.return_value = []

    mock_api.retry_job.return_value = RequeueOutcome(1, JobState.QUEUED, fresh=False)
    mock_api.retry_jobs.return_value = ManyOutcome(
        outcomes=(
            RequeueOutcome(1, JobState.QUEUED, fresh=False),
            RequeueOutcome(2, JobState.QUEUED, fresh=False),
        ),
        refused=(),
    )
    mock_api.cancel_job.return_value = CancelOutcome(1, JobState.CANCELLED, False)
    mock_api.cancel_jobs.return_value = ManyOutcome(
        outcomes=(CancelOutcome(1, JobState.CANCELLED, False),), refused=()
    )
    mock_api.delete_job.return_value = DeleteOutcome(1, JobState.FINISHED)
    mock_api.delete_jobs.return_value = 5
    mock_api.purge_queue.return_value = 5

    # AdminAPI.list_queues returns per-queue dicts with the jorb_queue
    # control fields alongside (defaults when no control row exists).
    mock_api.list_queues.return_value = [
        {
            "name": "default",
            "paused": False,
            "max_active_jobs": None,
            "rate_limit": None,
            "rate_period_seconds": 60.0,
            "lane_limits": False,
        },
        {
            "name": "high",
            "paused": True,
            "max_active_jobs": 4,
            "rate_limit": 10,
            "rate_period_seconds": 60.0,
            "lane_limits": False,
        },
        {
            "name": "low",
            "paused": False,
            "max_active_jobs": None,
            "rate_limit": None,
            "rate_period_seconds": 60.0,
            "lane_limits": False,
        },
    ]

    # AdminAPI.queue_stats returns a LIST of per-queue stat dicts
    # (QueueStats.to_dict()), all values JSON-serializable.
    mock_api.queue_stats.return_value = [
        {
            "queue": "default",
            "queued": 10,
            "scheduled": 3,
            "claimed": 0,
            "running": 5,
            "waiting": 1,
            "finished": 100,
            "dead_lettered": 2,
            "cancelled": 0,
            "skipped": 0,
            "total": 118,
            "backlog_oldest_age_seconds": 7200.0,
            "paused": False,
            "max_active_jobs": None,
            "rate_limit": None,
            "rate_period_seconds": 60.0,
            "lane_limits": False,
        },
    ]

    # AdminAPI.list_workers returns jorb_worker registry rows: liveness,
    # heartbeat age, and the currently claimed job (datetimes as ISO strings).
    mock_api.list_workers.return_value = [
        {
            "id": 1,
            "host": "host1",
            "pid": 1234,
            "queue": "default",
            "capabilities": ["test"],
            "app_version": None,
            "version": None,
            "started_at": datetime.now().isoformat(),
            "last_seen_at": datetime.now().isoformat(),
            "shutdown_at": None,
            "last_seen_age_seconds": 3.0,
            "live": True,
            "not_claiming": False,
            "job_threads": 8,
            "job_threads_abandoned": 0,
            "current_job_id": 1,
            "current_job_name": "test.Job",
            "current_job_state": "running",
        },
        {
            "id": 2,
            "host": "host2",
            "pid": 5678,
            "queue": "default",
            "capabilities": ["test"],
            "app_version": "2026.07.28",
            "version": None,
            "started_at": datetime.now().isoformat(),
            "last_seen_at": datetime.now().isoformat(),
            "shutdown_at": None,
            "last_seen_age_seconds": 8.0,
            "live": True,
            "not_claiming": False,
            "job_threads": 8,
            "job_threads_abandoned": 0,
            "current_job_id": None,
            "current_job_name": None,
            "current_job_state": None,
        },
    ]

    # AdminAPI.worker_stats: registry-based aggregate counts.
    mock_api.worker_stats.return_value = {
        "workers_live": 2,
        "stale_workers": 0,
        "shutdown_workers": 1,
        "total_registered": 3,
        "per_queue": {"default": 2},
    }

    # The protocol object: list answers rows, describe reads them out (here
    # the rows are already the dicts), retry answers a RetryOutcome.
    letters = AsyncMock(spec=JobDeadLetters)
    letters.describe.side_effect = lambda row: row
    mock_api.dead_letters = letters
    letters.list.return_value = [
        {
            "id": 10,
            "queue": "default",
            "job_name": "test.FailedJob",
            "state": "dead_lettered",
            "error_message": "test error",
            "error_count": 10,
            "created_at": datetime.now().isoformat(),
        },
    ]

    letters.retry.return_value = RetryOutcome(taken=(10,))

    # Queue control plane and requeue/history/steps surfaces.
    _now = datetime.now(UTC)
    _control = {
        "name": "default",
        "paused": False,
        "max_active_jobs": None,
        "rate_limit": None,
        "rate_period_seconds": 60.0,
        "lane_limits": False,
        "max_pending_per_owner": None,
        "circuit_failure_threshold": None,
        "circuit_failure_window_seconds": None,
        "circuit_recovery_seconds": 60.0,
        "circuit_probe_lease_seconds": 300.0,
        "created_at": _now,
        "updated_at": _now,
    }
    mock_api.pause_queue.return_value = QueueControlOutcome.from_row(
        {**_control, "paused": True}
    )
    mock_api.resume_queue.return_value = QueueControlOutcome.from_row(_control)
    mock_api.get_queue_control.return_value = {
        **_control,
        "created_at": _now.isoformat(),
        "updated_at": _now.isoformat(),
    }
    mock_api.set_queue_control.return_value = QueueControlOutcome.from_row(_control)

    mock_api.rerun_job.return_value = RequeueOutcome(1, JobState.QUEUED, fresh=True)
    mock_api.get_job_history.return_value = [
        {
            "id": 1,
            "job_id": 1,
            "created_at": datetime.now().isoformat(),
            "event": "enqueued",
            "actor_id": None,
            "actor_via": None,
            "detail": {"queue": "default", "job_name": "test.Job"},
        },
        {
            "id": 2,
            "job_id": 1,
            "created_at": datetime.now().isoformat(),
            "event": "claimed",
            "actor_id": None,
            "actor_via": None,
            "detail": {
                "from": "queued",
                "run_epoch": 1,
                "error_count": 0,
                "worker_host": "host1",
                "worker_pid": 1234,
            },
        },
    ]
    mock_api.get_job_steps.return_value = [
        {
            "job_id": 1,
            "step_seq": 1,
            "name": "fetch",
            "output": {"n": 7},
            "error": None,
            "run_epoch": 1,
            "started_at": datetime.now().isoformat(),
            "finished_at": datetime.now().isoformat(),
            "duration_seconds": 0.05,
        },
    ]

    # AdminAPI.get_stats return shape (fully JSON-serializable).
    # Rates are per-second over `window_seconds`, levels are instants; see
    # tests/test_metrics_saturation.py for what each one means and is worth.
    mock_api.get_stats.return_value = {
        "period_start": (datetime.now() - timedelta(hours=24)).isoformat(),
        "period_end": datetime.now().isoformat(),
        "window_seconds": 86400.0,
        "queue": None,
        "state_counts": {"finished": 950, "dead_lettered": 50},
        "finished_count": 950,
        "dead_lettered_count": 50,
        "cancelled_count": 0,
        "skipped_count": 0,
        "terminal_count": 1000,
        "throughput_per_second": 1000 / 86400,
        "arrival_count": 1200,
        "arrival_rate_per_second": 1200 / 86400,
        "retry_count": 120,
        "retry_rate_per_second": 120 / 86400,
        "dead_lettered_per_second": 50 / 86400,
        "avg_duration_seconds": 12.3,
        "avg_wait_seconds": 4.5,
        "max_wait_seconds": 31.0,
        "backlog": {
            "per_queue": {
                "default": {"backlog_depth": 200, "backlog_oldest_age_seconds": 95.0}
            },
            "backlog_depth": 200,
            "backlog_oldest_age_seconds": 95.0,
        },
        "inflight": {
            "inflight": 40,
            "stuck": 2,
            "stuck_after_seconds": 300.0,
            "inflight_oldest_age_seconds": 610.0,
        },
        "storage": {
            "tables": {
                "jorb": {
                    "total_bytes": 7_110_656,
                    "table_bytes": 2_383_872,
                    "index_bytes": 4_726_784,
                    "live_tuples": 20000,
                    "dead_tuples": 1000,
                    "dead_tuple_ratio": 1000 / 21000,
                    "last_autovacuum": datetime.now().isoformat(),
                    "last_autoanalyze": datetime.now().isoformat(),
                },
            },
            "total_bytes": 7_110_656,
            "dead_tuple_ratio": 1000 / 21000,
        },
        "notify_queue_usage": 0.0,
        "top_errors": [
            {
                "job_name": "test.FailedJob",
                "error_count": 50,
                "latest_error": "boom",
            },
        ],
    }

    # Schedule rows come straight from jorb_schedule (dict(record)):
    # datetime columns stay datetime objects.
    mock_api.list_schedules.return_value = [
        {
            "id": 1,
            "name": "test-schedule",
            "job_name": "test.Job",
            "cron": "0 * * * *",
            "every_seconds": None,
            "anchor": None,
            "timezone": "UTC",
            "enabled": True,
            "queue": "default",
            "next_run_at": datetime.now() + timedelta(hours=1),
            "last_fired_at": None,
        },
    ]

    mock_api.get_schedule.return_value = {
        "id": 1,
        "name": "test-schedule",
        "job_name": "test.Job",
        "dag_name": None,
        "cron": "0 * * * *",
        "every_seconds": None,
        "anchor": None,
        "tenant_kind": None,
        "tenant_id": None,
        "tenant_hierarchy": [],
        "tenant_slug": "",
        "enabled": True,
        "queue": "default",
        "kwargs": {},
        "priority": 100,
        "capability": None,
        "timezone": "UTC",
        "description": None,
        "next_run_at": datetime.now() + timedelta(hours=1),
        "max_active_runs": 1,
        "jitter_seconds": 0,
        "backfill_limit": 0,
        "backpressure_threshold": 1000,
        "disable_after_failures": 5,
        "run_count": 100,
        "fired_count": 95,
        "failed_count": 5,
        "skipped_count": 0,
        "consecutive_failures": 0,
        "consecutive_job_failures": 0,
        "disabled_reason": None,
        "last_run_at": None,
        "last_fired_at": None,
        "last_failed_at": None,
    }

    # AdminAPI.create_schedule returns the newly created schedule row.
    mock_api.create_schedule.return_value = {
        "id": 1,
        "name": "test-schedule",
        "job_name": "test.Job",
        "dag_name": None,
        "cron": "0 * * * *",
        "every_seconds": None,
        "anchor": None,
        "timezone": "UTC",
        "enabled": True,
        "queue": "default",
        "next_run_at": datetime.now() + timedelta(hours=1),
    }

    mock_api.enable_schedule.return_value = ScheduleSwitched(
        name="test-schedule", enabled=True, next_run_at=None
    )
    mock_api.disable_schedule.return_value = ScheduleSwitched(
        name="test-schedule", enabled=False, next_run_at=None
    )
    mock_api.delete_schedule.return_value = ScheduleDeleted(name="test-schedule")

    # jorb_schedule_log rows: fired_at is a datetime (CLI calls .strftime).
    mock_api.get_schedule_history.return_value = [
        {
            "fired_at": datetime.now(),
            "result": "fired",
            "job_id": 100,
            "duration_ms": 1500,
            "skip_reason": None,
            "error_message": None,
        },
    ]

    mock_api.get_schedule_stats.return_value = [
        {
            "name": "test-schedule",
            "enabled": True,
            "run_count": 100,
            "fired_count": 95,
            "failed_count": 5,
            "skipped_count": 0,
            "fired_rate_pct": 95.0,
            "next_run_at": datetime.now() + timedelta(hours=1),
        },
    ]

    return mock_api


# ============================================================================
# Test Job Commands
# ============================================================================


class TestJobsCommands:
    """Test 'jobs' command group."""

    def test_jobs_list_default(self, mock_admin_api):
        """Test jobs list with default options."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "jobs", "list"])

            # Should succeed
            assert result.exit_code == 0
            assert "test.Job" in result.output
            assert "queued" in result.output or "QUEUED" in result.output.upper()

            # Verify API was called with defaults
            mock_admin_api.list_jobs.assert_called_once()

    def test_jobs_list_with_filters(self, mock_admin_api):
        """Test jobs list with filters."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(
                [
                    "--config",
                    "test.py",
                    "jobs",
                    "list",
                    "--queue",
                    "default",
                    "--state",
                    "queued",
                    "--limit",
                    "10",
                ],
            )

            assert result.exit_code == 0
            mock_admin_api.list_jobs.assert_called_once()

    def test_jobs_list_json_output(self, mock_admin_api):
        """--json is the machine-readable form of the SAME rows: a scraper
        parses it, so it has to BE the AdminAPI's answer, not a string that
        merely opens with a bracket."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "jobs", "list", "--json"])

            assert result.exit_code == 0
            payload = json.loads(result.output)
            assert payload == mock_admin_api.list_jobs.return_value
            assert [job["id"] for job in payload] == [1, 2]
            assert [job["job_name"] for job in payload] == ["test.Job", "test.Job2"]

    def test_jobs_inspect(self, mock_admin_api):
        """Test jobs inspect command."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "jobs", "inspect", "1"])

            assert result.exit_code == 0
            assert "test.Job" in result.output
            mock_admin_api.get_job.assert_called_once_with(1)

    def test_jobs_inspect_json(self, mock_admin_api):
        """--json emits the whole JobView record, not a rendering of it."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(
                ["--config", "test.py", "jobs", "inspect", "1", "--json"],
            )

            assert result.exit_code == 0
            mock_admin_api.get_job.assert_called_once_with(1)
            payload = json.loads(result.output)
            assert payload == mock_admin_api.get_job.return_value
            # the fields a caller actually reaches for survive the trip
            assert payload["job_name"] == "test.Job"
            assert payload["kwargs"] == {"key": "value"}
            assert payload["admin_data"] == {"note": "annotated"}
            assert payload["timeout_seconds"] == 60

    def test_jobs_inspect_prints_the_lane_when_the_job_has_one(self, mock_admin_api):
        """`inspect` used to be the one command that could not show a job's
        fair-share lane.

        On a queue with lane_limits the queue's max_active_jobs and
        rate_limit are counted per `lane`, so this string decides
        which cap holds the job back -- and the command whose whole job is to
        show everything about a job printed nothing about it.
        """
        mock_admin_api.get_job.return_value = {
            **mock_admin_api.get_job.return_value,
            "lane": "tenant-acme",
        }
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "jobs", "inspect", "1"])

            assert result.exit_code == 0, result.output
            assert "Lane:            tenant-acme" in result.output

    def test_jobs_inspect_omits_the_lane_when_the_job_has_none(self, mock_admin_api):
        """Unset optional fields stay off the screen, like Identity and Tags:
        a lane-unlimited job has no lane to name, and a blank line would read
        as one."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "jobs", "inspect", "1"])

            assert result.exit_code == 0, result.output
            assert "Lane:" not in result.output

    def test_jobs_retry_is_gone(self, mock_admin_api):
        """`jobs retry` duplicated `dead-letters retry`; it is not a verb."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "jobs", "retry", "1", "2"])

            assert result.exit_code == 2

    def test_jobs_cancel(self, mock_admin_api):
        """Test jobs cancel command."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "jobs", "cancel", "1"])

            assert result.exit_code == 0
            # One id or many, the CLI calls the list verb: one shape
            mock_admin_api.cancel_jobs.assert_called_once_with(
                (1,), actor=CLI_ACTOR, reason=None
            )
            assert "Job 1 cancelled" in result.output

    def test_jobs_delete_with_yes(self, mock_admin_api):
        """Test jobs delete with --yes."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(
                ["--config", "test.py", "jobs", "delete", "1", "--yes"],
            )

            assert result.exit_code == 0
            # The CLI deletes each named job via delete_job
            mock_admin_api.delete_job.assert_called_once_with(1)
            assert "Job 1 deleted" in result.output

    def test_jobs_cancel_refused_exits_one(self, mock_admin_api):
        mock_admin_api.cancel_jobs.return_value = ManyOutcome(
            outcomes=(), refused=((1, "Job 1 is finished: it already has its outcome"),)
        )
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "jobs", "cancel", "1"])

            assert result.exit_code == 1
            assert "Job 1 is finished: it already has its outcome" in result.stderr

    def test_jobs_cancel_bulk_counts_refusals_as_failures(self, mock_admin_api):
        """The bulk form reports every id and still exits non-zero, so a
        refused member cannot be chained past with `&&`."""
        mock_admin_api.cancel_jobs.return_value = ManyOutcome(
            outcomes=(CancelOutcome(1, JobState.CANCELLED, False),),
            refused=((2, "Job 2 not found"),),
        )
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "jobs", "cancel", "1", "2"])

            assert result.exit_code == 1
            assert "Job 1 cancelled" in result.stdout
            assert "Done: 1" in result.stdout
            assert "Job 2 not found" in result.stderr
            assert "Refused: 1" in result.stderr

    def test_jobs_rerun_refused_exits_one(self, mock_admin_api):
        mock_admin_api.rerun_job.side_effect = OperatingRefused(
            "Job 1 is queued: only a dead_lettered, cancelled, finished job is rerun"
        )
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "jobs", "rerun", "1"])

            assert result.exit_code == 1
            assert "Job 1 is queued" in result.stderr

    def test_jobs_rerun(self, mock_admin_api):
        """jobs rerun defaults to a FRESH restart (that is what rerun means)."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "jobs", "rerun", "1"])

            assert result.exit_code == 0
            assert "fresh restart" in result.output
            mock_admin_api.rerun_job.assert_called_once_with(
                1, fresh=True, actor=CLI_ACTOR, reason=None
            )

    def test_jobs_rerun_resume(self, mock_admin_api):
        """jobs rerun --resume keeps checkpoints (continue an interrupted job)."""
        mock_admin_api.rerun_job.return_value = RequeueOutcome(
            1, JobState.QUEUED, fresh=False
        )
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "jobs", "rerun", "1", "--resume"])

            assert result.exit_code == 0
            assert "checkpoints kept" in result.output
            mock_admin_api.rerun_job.assert_called_once_with(
                1, fresh=False, actor=CLI_ACTOR, reason=None
            )

    def test_jobs_history(self, mock_admin_api):
        """Test jobs history command."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "jobs", "history", "1"])

            assert result.exit_code == 0
            assert "enqueued" in result.output
            assert "claimed" in result.output
            mock_admin_api.get_job_history.assert_called_once_with(1)

    def test_jobs_steps(self, mock_admin_api):
        """Test jobs steps command."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "jobs", "steps", "1"])

            assert result.exit_code == 0
            assert "fetch" in result.output
            mock_admin_api.get_job_steps.assert_called_once_with(1)


# ============================================================================
# Test Queue Commands
# ============================================================================


class TestQueuesCommands:
    """Test 'queues' command group."""

    def test_queues_list(self, mock_admin_api):
        """Test queues list command."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "queues", "list"])

            assert result.exit_code == 0
            assert "default" in result.output
            assert "high" in result.output
            mock_admin_api.list_queues.assert_called_once()

    def test_queues_list_marks_a_lane_limited_queues_limits_per_lane(
        self, mock_admin_api
    ):
        """A bare number in the limit column read as a queue-wide cap.

        With lane_limits both limits count PER lane, so "4"
        against a queue running forty jobs reads as a limit that has stopped
        working -- and the operator goes debugging the claim path instead of
        counting lanes. The scope travels ON the number, the same "/lane"
        vocabulary the web queues table prints.
        """
        mock_admin_api.list_queues.return_value = [
            {
                "name": "ingest",
                "paused": False,
                "max_active_jobs": 4,
                "rate_limit": 10,
                "rate_period_seconds": 60.0,
                "lane_limits": True,
            },
        ]
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "queues", "list"])

            assert result.exit_code == 0, result.output
            assert "4 /lane" in result.output
            assert "10 /lane" in result.output

    def test_queues_list_leaves_a_queue_wide_limit_unmarked(self, mock_admin_api):
        """The default scope is queue-wide, and marking it would make the
        marker noise instead of news: the fixture's 'high' queue caps at 4
        without lane_limits."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "queues", "list"])

            assert result.exit_code == 0, result.output
            assert "/lane" not in result.output

    def test_queues_list_does_not_scope_an_unlimited_limit(self, mock_admin_api):
        """'-' is the absence of a cap, and "- /lane" would read as a cap that
        exists. Only a real number carries the scope."""
        mock_admin_api.list_queues.return_value = [
            {
                "name": "ingest",
                "paused": False,
                "max_active_jobs": 4,
                "rate_limit": None,
                "rate_period_seconds": 60.0,
                "lane_limits": True,
            },
        ]
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "queues", "list"])

            assert result.exit_code == 0, result.output
            assert "4 /lane" in result.output
            assert "- /lane" not in result.output

    def test_queues_stats(self, mock_admin_api):
        """Test queues stats command."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "queues", "stats"])

            assert result.exit_code == 0
            mock_admin_api.queue_stats.assert_called()

    def test_queues_stats_marks_a_lane_limited_queues_limits_per_lane(
        self, mock_admin_api
    ):
        """The Limits cell is the one place the two numbers appear NEXT TO the
        counts they govern, so it is the place the scope matters most.

        `queues list` carried "/lane" and this row did not, which is worse
        than neither carrying it: the row prints ``Running 40`` and
        ``conc=4`` side by side, and an operator reading a limit that appears
        to have been blown by a factor of ten goes debugging the claim path
        instead of counting lanes.
        """
        mock_admin_api.queue_stats.return_value = [
            {
                **mock_admin_api.queue_stats.return_value[0],
                "queue": "ingest",
                "max_active_jobs": 4,
                "rate_limit": 10,
                "rate_period_seconds": 60.0,
                "lane_limits": True,
            },
        ]
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "queues", "stats"])

            assert result.exit_code == 0, result.output
            assert "conc=4 /lane" in result.output
            assert "rate=10/60s /lane" in result.output

    def test_queues_stats_leaves_a_queue_wide_limit_unmarked(self, mock_admin_api):
        """Queue-wide is the default scope; marking it would make the marker
        noise rather than news."""
        mock_admin_api.queue_stats.return_value = [
            {
                **mock_admin_api.queue_stats.return_value[0],
                "max_active_jobs": 4,
                "rate_limit": 10,
                "lane_limits": False,
            },
        ]
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "queues", "stats"])

            assert result.exit_code == 0, result.output
            assert "conc=4" in result.output
            assert "/lane" not in result.output

    def test_queues_stats_json(self, mock_admin_api):
        """--json is the per-queue stat records, verbatim: a dashboard reads
        the counts out of it."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "queues", "stats", "--json"])

            assert result.exit_code == 0
            mock_admin_api.queue_stats.assert_called_once_with()
            payload = json.loads(result.output)
            assert payload == mock_admin_api.queue_stats.return_value
            assert payload[0]["queue"] == "default"
            assert payload[0]["queued"] == 10
            assert payload[0]["total"] == 118

    def test_queues_clear_with_yes(self, mock_admin_api):
        """Test queues purge with --yes."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(
                [
                    "--config",
                    "test.py",
                    "queues",
                    "purge",
                    "default",
                    "--yes",
                ],
            )

            assert result.exit_code == 0
            # The CLI clears queues via purge_queue
            mock_admin_api.purge_queue.assert_called_once()

    def test_queues_pause(self, mock_admin_api):
        """Test queues pause command."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "queues", "pause", "default"])

            assert result.exit_code == 0
            assert "paused" in result.output
            mock_admin_api.pause_queue.assert_called_once_with("default")

    def test_queues_resume(self, mock_admin_api):
        """Test queues resume command."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "queues", "resume", "default"])

            assert result.exit_code == 0
            assert "resumed" in result.output
            mock_admin_api.resume_queue.assert_called_once_with("default")

    def test_queues_limits_show_current(self, mock_admin_api):
        """queues limits with no options shows the current control row."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "queues", "limits", "default"])

            assert result.exit_code == 0
            mock_admin_api.get_queue_control.assert_called_once_with("default")
            mock_admin_api.set_queue_control.assert_not_called()

    def test_queues_limits_set(self, mock_admin_api):
        """queues limits with options updates the control row."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(
                [
                    "--config",
                    "test.py",
                    "queues",
                    "limits",
                    "default",
                    "--max-active-jobs",
                    "4",
                ],
            )

            assert result.exit_code == 0
            mock_admin_api.set_queue_control.assert_called_once()
            args, kwargs = mock_admin_api.set_queue_control.call_args
            assert args == ("default",)
            assert kwargs["max_active_jobs"] == 4
            # Options NOT passed must arrive as the UNSET sentinel so the
            # UPDATE leaves those columns alone -- None would CLEAR them.
            assert isinstance(kwargs["rate_limit"], Unset)
            assert kwargs["rate_period_seconds"] is None

    def test_queues_limits_clear_uses_none_not_unset(self, mock_admin_api):
        """'--max-active-jobs none' explicitly CLEARS the limit (None)."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(
                [
                    "--config",
                    "test.py",
                    "queues",
                    "limits",
                    "default",
                    "--max-active-jobs",
                    "none",
                ],
            )

            assert result.exit_code == 0
            _, kwargs = mock_admin_api.set_queue_control.call_args
            # None (clear), distinct from UNSET (leave alone)
            assert kwargs["max_active_jobs"] is None
            assert not isinstance(kwargs["max_active_jobs"], Unset)
            assert isinstance(kwargs["rate_limit"], Unset)

    def test_queues_limits_rejects_non_integer(self, mock_admin_api):
        """A non-integer, non-'none' limit exits 2 without touching the DB."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(
                [
                    "--config",
                    "test.py",
                    "queues",
                    "limits",
                    "default",
                    "--max-active-jobs",
                    "lots",
                ],
            )

            assert result.exit_code == 2
            mock_admin_api.set_queue_control.assert_not_called()

    def test_queues_show(self, mock_admin_api):
        """Test queues show command."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "queues", "show", "default"])

            assert result.exit_code == 0
            mock_admin_api.get_queue_control.assert_called_once_with("default")
            mock_admin_api.queue_stats.assert_called_once_with(queue="default")


# ============================================================================
# Test Worker Commands
# ============================================================================


class TestWorkersCommands:
    """Test 'workers' command group."""

    def test_workers_list(self, mock_admin_api):
        """Test workers list command."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "workers", "list"])

            assert result.exit_code == 0
            mock_admin_api.list_workers.assert_called_once()

    def test_workers_stats(self, mock_admin_api):
        """Test workers stats command."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "workers", "stats"])

            assert result.exit_code == 0
            mock_admin_api.worker_stats.assert_called_once()


# ============================================================================
# Test dead letters Commands
# ============================================================================


class TestDLQCommands:
    """Test the 'dead-letters' command group."""

    def test_dead_letters_list(self, mock_admin_api):
        """Test dead letters list command."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "dead-letters", "list"])

            assert result.exit_code == 0
            mock_admin_api.dead_letters.list.assert_called_once()

    def test_dead_letters_retry(self, mock_admin_api):
        """`dead-letters retry` requeues the named ids through one call."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "dead-letters", "retry", "10"])

            assert result.exit_code == 0, result.output
            (ids,), kwargs = mock_admin_api.dead_letters.retry.call_args
            assert ids == (10,) and kwargs == {
                "of": None,
                "job_name": None,
                "actor": CLI_ACTOR,
                "reason": None,
                "dry_run": False,
            }

    def test_dead_letters_retry_refused_exits_one(self, mock_admin_api):
        """An id that was not requeued is named and the command exits 1."""
        mock_admin_api.dead_letters.retry.return_value = RetryOutcome(
            taken=(), refused=(Refused(10, Refusal.NOT_FOUND, "no job 10"),)
        )
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "dead-letters", "retry", "10"])

            assert result.exit_code == 1
            assert "no job 10" in result.stderr


# ============================================================================
# Test Metrics Commands
# ============================================================================


class TestMetricsCommands:
    """Test 'metrics' command."""

    def test_metrics(self, mock_admin_api):
        """Test metrics command."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "stats"])

            assert result.exit_code == 0
            # The CLI fetches metrics via get_stats
            mock_admin_api.get_stats.assert_called_once()

    def test_metrics_json(self, mock_admin_api):
        """--json is the metrics document itself: alerting rules read the
        nested backlog/inflight/storage sections straight out of it."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "stats", "--json"])

            assert result.exit_code == 0

            mock_admin_api.get_stats.assert_called_once()
            kwargs = mock_admin_api.get_stats.call_args.kwargs
            assert kwargs["queue"] is None
            # the default window is the last 24h, ending now
            window = datetime.now(UTC) - kwargs["since"]
            assert timedelta(hours=24) <= window <= timedelta(hours=24, minutes=1)

            payload = json.loads(result.output)
            assert payload == mock_admin_api.get_stats.return_value
            assert payload["finished_count"] == 950
            assert payload["backlog"]["backlog_depth"] == 200
            assert payload["inflight"]["stuck"] == 2
            assert payload["top_errors"][0]["job_name"] == "test.FailedJob"


# ============================================================================
# Test Schedule Commands
# ============================================================================


class TestScheduleCommands:
    """Test the 'schedules' command group."""

    def test_schedule_list(self, mock_admin_api):
        """Test schedule list command."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "schedules", "list"])

            assert result.exit_code == 0
            mock_admin_api.list_schedules.assert_called_once()

    def test_schedule_show(self, mock_admin_api):
        """A non-numeric argument is looked up BY NAME, and the row that
        comes back is what gets printed -- cron expression, safety limits
        and counters included."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(
                ["--config", "test.py", "schedules", "show", "test-schedule"],
            )

            assert result.exit_code == 0
            mock_admin_api.get_schedule.assert_called_once_with("test-schedule")

            sched = mock_admin_api.get_schedule.return_value
            assert f"Schedule: {sched['name']}" in result.output
            assert sched["cron"] in result.output
            assert sched["job_name"] in result.output
            assert f"Total Runs:            {sched['run_count']}" in result.output
            assert f"Fired:                 {sched['fired_count']}" in result.output
            # The backfill bound is spelled out rather than shown as a bare 0,
            # which reads as a missing value rather than as a policy.
            assert (
                "Missed-Tick Backfill:  0 (missed ticks are skipped)" in result.output
            )

    def test_schedule_show_reports_a_backfill_bound(self, mock_admin_api):
        """`show` is where an operator confirms a schedule opted in.

        There is no `schedule update`, so the value a schedule was CREATED with
        is the value it has -- and a knob that can only be set at creation has
        to be readable afterwards or nobody can tell what a running install is
        configured to do after an outage.
        """
        mock_admin_api.get_schedule.return_value |= {"backfill_limit": 3}
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(
                ["--config", "test.py", "schedules", "show", "test-schedule"]
            )

            assert result.exit_code == 0
            assert (
                "Missed-Tick Backfill:  3 most recent missed tick(s)" in result.output
            )

    def test_schedule_add_passes_the_backfill_bound_through(self, mock_admin_api):
        """`--backfill-limit` reaches the column, and defaults to 0.

        The flag is the entire opt-in surface for the feature: an option that
        parsed and was then dropped on the floor would leave every schedule on
        the default while `show` cheerfully reported the bound.
        """
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(
                [
                    "--config",
                    "test.py",
                    "schedules",
                    "add",
                    "test-schedule",
                    "test.Job",
                    "0 * * * *",
                    "--backfill-limit",
                    "5",
                ],
            )

            assert result.exit_code == 0
            assert mock_admin_api.create_schedule.call_args.args[0].backfill_limit == 5

        mock_admin_api.create_schedule.reset_mock()
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(
                [
                    "--config",
                    "test.py",
                    "schedules",
                    "add",
                    "test-schedule",
                    "test.Job",
                    "0 * * * *",
                ],
            )

            assert result.exit_code == 0
            assert mock_admin_api.create_schedule.call_args.args[0].backfill_limit == 0

    def test_schedule_add(self, mock_admin_api):
        """Test schedule add command."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(
                [
                    "--config",
                    "test.py",
                    "schedules",
                    "add",
                    "test-schedule",
                    "test.Job",
                    "0 * * * *",
                ],
            )

            assert result.exit_code == 0
            # The CLI creates schedules via create_schedule
            mock_admin_api.create_schedule.assert_called_once()

    def test_schedule_add_every(self, mock_admin_api):
        """--every-seconds SECONDS creates an interval schedule (any positive number,
        an uneven one too), counted from --anchor when given."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(
                [
                    "--config",
                    "test.py",
                    "schedules",
                    "add",
                    "ninety",
                    "test.Job",
                    "--every-seconds",
                    "90",
                    "--anchor",
                    "2026-01-01T02:00:00+00:00",
                ],
            )

            assert result.exit_code == 0, result.output
            spec = mock_admin_api.create_schedule.call_args.args[0]
            assert spec.cron is None and spec.every_seconds == 90.0
            assert spec.anchor == datetime(2026, 1, 1, 2, tzinfo=UTC)

    @pytest.mark.parametrize(
        "timing",
        [
            [],
            ["0 * * * *", "--every-seconds", "60"],
            ["--every-seconds", "60", "--anchor", "2026-01-01T02:00:00"],
            ["0 * * * *", "--anchor", "2026-01-01T02:00:00+00:00"],
        ],
    )
    def test_schedule_add_refuses_a_timing_it_cannot_take(self, mock_admin_api, timing):
        """No timing, two timings, a naive anchor, an anchor on a cron: each
        refused by name before anything is created."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(
                ["--config", "test.py", "schedules", "add", "x", "test.Job", *timing],
            )

            assert result.exit_code == 2, result.output
            mock_admin_api.create_schedule.assert_not_called()

    def test_schedule_enable(self, mock_admin_api):
        """The named schedule is enabled; a missing one is the verb's refusal."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(
                [
                    "--config",
                    "test.py",
                    "schedules",
                    "enable",
                    "test-schedule",
                ],
            )

            assert result.exit_code == 0
            mock_admin_api.enable_schedule.assert_called_once_with("test-schedule")
            assert "Schedule enabled: test-schedule" in result.output

    def test_schedule_run(self, mock_admin_api):
        """The schedule is addressed by its name, fired now, and the job that
        runs it is printed."""
        mock_admin_api.run_schedule_now.return_value = {
            "name": "test-schedule",
            "job_id": 77,
        }
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(
                ["--config", "test.py", "schedules", "run", "test-schedule"]
            )

            assert result.exit_code == 0
            mock_admin_api.run_schedule_now.assert_called_once_with("test-schedule")
            assert "Schedule fired: test-schedule -> job 77" in result.output

    def test_schedule_run_refusal_exits_nonzero(self, mock_admin_api):
        """A disabled schedule is refused by name, and the command says so."""
        mock_admin_api.run_schedule_now.side_effect = ValueError(
            "Schedule 1 is disabled: enable it first"
        )
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(
                ["--config", "test.py", "schedules", "run", "test-schedule"]
            )
        assert result.exit_code != 0
        assert "disabled" in result.output + result.stderr

    def test_schedule_enable_exits_nonzero_on_error(self, mock_admin_api):
        """A deploy script doing `hyper jobs schedules enable X && next` must
        NOT proceed when the enable failed. These verbs used to print the
        error and exit 0."""
        mock_admin_api.enable_schedule.side_effect = RuntimeError("db exploded")
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(
                ["--config", "test.py", "schedules", "enable", "test-schedule"]
            )
        # an unexpected failure is the command framework's to report: one
        # line naming the command and the error, a non-zero exit
        assert result.exit_code != 0
        assert "db exploded" in result.output + result.stderr

    def test_schedule_disable_exits_nonzero_on_error(self, mock_admin_api):
        mock_admin_api.disable_schedule.side_effect = RuntimeError("db exploded")
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(
                ["--config", "test.py", "schedules", "disable", "test-schedule"]
            )
        assert result.exit_code != 0
        assert "db exploded" in result.output + result.stderr

    def test_schedule_disable(self, mock_admin_api):
        """The named schedule is disabled; a missing one is the verb's refusal."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(
                [
                    "--config",
                    "test.py",
                    "schedules",
                    "disable",
                    "test-schedule",
                ],
            )

            assert result.exit_code == 0
            mock_admin_api.disable_schedule.assert_called_once_with("test-schedule")
            assert "Schedule disabled: test-schedule" in result.output

    def test_schedule_delete_with_yes(self, mock_admin_api):
        """Test schedule delete skipping confirmation.

        -y/--yes, the same flag every other destructive verb takes.
        """
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(
                [
                    "--config",
                    "test.py",
                    "schedules",
                    "delete",
                    "test-schedule",
                    "--yes",
                ],
            )

            assert result.exit_code == 0
            mock_admin_api.delete_schedule.assert_called_once()

    def test_schedule_history(self, mock_admin_api):
        """History is fetched for the NAMED schedule, with the command's own
        defaults (no result filter, 50 rows), and every row is rendered."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(
                [
                    "--config",
                    "test.py",
                    "schedules",
                    "history",
                    "test-schedule",
                ],
            )

            assert result.exit_code == 0
            mock_admin_api.get_schedule.assert_called_once_with("test-schedule")
            mock_admin_api.get_schedule_history.assert_called_once_with(
                "test-schedule",
                result_filter=None,
                limit=50,
            )

            entry = mock_admin_api.get_schedule_history.return_value[0]
            assert "Execution History: test-schedule" in result.output
            # the table truncates the column, so match the part it keeps
            assert entry["fired_at"].strftime("%Y-%m-%d %H:%M") in result.output
            assert str(entry["job_id"]) in result.output
            assert f"{entry['duration_ms']}ms" in result.output
            assert "Total: 1 execution(s)" in result.output

    @pytest.mark.parametrize("given", ["fired", "failed", "skipped"])
    def test_schedule_history_result_is_one_a_row_can_carry(
        self, mock_admin_api, given
    ):
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(
                ["--config", "test.py", "schedules", "history", "s", "--result", given]
            )
            assert result.exit_code == 0, result.output
            mock_admin_api.get_schedule_history.assert_called_once_with(
                "s", result_filter=given, limit=50
            )

    def test_schedule_history_refuses_a_result_no_row_carries(self, mock_admin_api):
        """`--result failure` used to list nothing, silently: no row says
        'failure'. It is refused naming the three it can be."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(
                [
                    "--config",
                    "test.py",
                    "schedules",
                    "history",
                    "s",
                    "--result",
                    "failure",
                ]
            )
            assert result.exit_code == 2, result.output
            assert "--result" in result.output and "failed" in result.output
            mock_admin_api.get_schedule_history.assert_not_called()

    def test_schedule_stats(self, mock_admin_api):
        """Test schedule stats command."""
        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "schedules", "stats"])

            assert result.exit_code == 0
            mock_admin_api.get_schedule_stats.assert_called_once()


# ============================================================================
# Test Helper Functions
# ============================================================================


class TestHelperFunctions:
    """The CLI's console helpers must RENDER their message — an exception
    swallowed into empty output would pass a does-not-raise test while
    every command using the helper printed nothing."""

    def test_print_success(self, capsys):
        from hyperdjango.jobs.cli import print_success

        print_success("Test message")
        assert "Test message" in capsys.readouterr().out

    def test_print_error(self, capsys):
        from hyperdjango.jobs.cli import print_error

        print_error("Test error")
        captured = capsys.readouterr()
        assert "Test error" in captured.out + captured.err

    def test_print_warning(self, capsys):
        from hyperdjango.jobs.cli import print_warning

        print_warning("Test warning")
        captured = capsys.readouterr()
        assert "Test warning" in captured.out + captured.err

    def test_an_unreadable_default_config_is_silent(
        self, tmp_path, capsys, monkeypatch
    ):
        """The ordinary run names no config file at all, and the
        default ./jobs.toml is not expected to exist. Warning there would
        put a line on every single command."""
        monkeypatch.chdir(tmp_path)  # no ./jobs.toml here

        ceiling = deployment_config(JobsOptions()).priority_ceiling

        assert ceiling == DEFAULT_PRIORITY_CEILING
        captured = capsys.readouterr()
        assert (captured.out, captured.err) == ("", "")

    def test_a_config_without_a_ceiling_takes_the_default_silently(
        self, tmp_path, capsys
    ):
        """The warning is about a config that could not be READ, not about
        one that simply declares no ceiling: a file without `priority_ceiling` is
        an ordinary deployment taking the default on purpose."""

        conf = tmp_path / "jobs.toml"
        conf.write_text("liveness_grace_seconds = 60\n")

        ceiling = deployment_config(JobsOptions(config=str(conf))).priority_ceiling

        assert ceiling == DEFAULT_PRIORITY_CEILING
        captured = capsys.readouterr()
        assert (captured.out, captured.err) == ("", "")

    def test_print_table(self, capsys):
        """The table renders its headers and every row's cells."""
        from hyperdjango.jobs.cli import print_table

        headers = ["ID", "Name", "Status"]
        rows = [["1", "test", "active"], ["2", "demo", "inactive"]]
        print_table(headers, rows)
        out = capsys.readouterr().out
        for cell in ("ID", "Status", "test", "inactive"):
            assert cell in out

    def test_print_table_pads_by_visible_width_not_ansi_length(self, capsys):
        """Colored cells must not skew the columns after them.

        `jobs steps` and `schedules history` color their status cells; the
        column math has to measure what the terminal SHOWS. Measured with
        len(), a colored "ok" pads its column to the escape codes' length
        and every later column drifts under the wrong header -- the exact
        misalignment the docs-only usability audit reported.
        """
        from hyperdjango.jobs.cli import print_table
        from hyperdjango.termout import Colors

        ok = f"{Colors.OKGREEN}ok{Colors.ENDC}"
        print_table(
            ["Seq", "Status", "Duration"],
            [["1", ok, "0.001s"], ["2", "timeout", "9.000s"]],
        )
        lines = capsys.readouterr().out.splitlines()
        # Both data rows must place Duration at the same visible offset.
        # (echo strips the codes itself on a non-tty, so alignment is the
        # whole observable claim here: the padding math must strip them too,
        # or the colored row's later columns land short of the header.)
        import re

        plain = [re.sub(r"\x1b\[[0-9;]*m", "", line) for line in lines]
        assert plain[2].index("0.001s") == plain[3].index("9.000s")

    def test_print_table_truncation_never_slices_an_escape_code(self, capsys):
        """A colored cell wider than its column loses the color whole --
        slicing mid-sequence would bleed color over the rest of the table."""
        from hyperdjango.jobs.cli import print_table

        wide = "\x1b[92m" + "x" * 200 + "\x1b[0m"
        print_table(["A", "B"], [[wide, "b"]])
        data_row = capsys.readouterr().out.splitlines()[2]
        assert "xxx" in data_row
        assert "\x1b[92m" not in data_row

    def test_print_table_truncates_nothing_when_the_row_fits(self, capsys):
        """The bug this rule replaced, in its plainest form.

        Twelve columns of two or three characters is nothing like 80 columns
        wide, and the old flat ``max_width // len(headers)`` cap cut every one
        of them to six anyway -- headers included. Width is only ever taken
        back from a row that does not fit.
        """
        from hyperdjango.jobs.cli import print_table

        headers = ["Queue", "Paused", "Queued", "Running", "Limits"]
        rows = [["orders", "no", "3", "1", "conc=5, rate=10/60s /lane"]]
        print_table(headers, rows, max_width=80)

        lines = capsys.readouterr().out.splitlines()
        for header in headers:
            assert header in lines[0]
        for cell in rows[0]:
            assert cell in lines[2]

    def test_print_table_never_truncates_a_header(self, capsys):
        """A cut header names no column.

        ``Scheduled`` came out as ``Sched`` on `queues stats`, which is not a
        shorter label -- it is a different word. A column floors at its own
        header even when that means the table overflows, because a table an
        operator can read wide beats one they cannot read at all.
        """
        from hyperdjango.jobs.cli import print_table

        headers = ["Queue", "Scheduled", "Cancelled", "Limits"]
        rows = [["q", "0", "0", "x" * 400]]
        print_table(headers, rows, max_width=40)

        lines = capsys.readouterr().out.splitlines()
        for header in headers:
            assert header in lines[0], lines[0]

    def test_print_table_shrinks_the_widest_column_first(self, capsys):
        """Overflow is paid for by whoever caused it.

        One long cell beside three short ones must not cost the short ones
        anything: they are already at or near their headers, and the row is
        only too wide because of the one column that is.
        """
        from hyperdjango.jobs.cli import print_table

        headers = ["Queue", "Paused", "Limits"]
        rows = [["orders", "no", "x" * 200]]
        print_table(headers, rows, max_width=40)

        lines = capsys.readouterr().out.splitlines()
        data = lines[2]
        # the two narrow columns are intact...
        assert data.startswith("orders  no      ")
        # ...and the whole row was brought inside the budget by the third
        assert len(data) == 40
        assert len(lines[0]) == 40


# ============================================================================
# Test Error Handling
# ============================================================================


class TestCLIErrorHandling:
    """Test CLI error handling.

    (A missing --config file is covered end-to-end, message by message, in
    tests/test_cli_errors.py::test_missing_config_file_exits_one — there is
    no second, weaker copy of it here.)
    """

    def test_invalid_job_id(self, mock_admin_api):
        """A job id nobody has is a FAILURE: `hyper jobs jobs inspect X` in a
        script must not report success for a job that does not exist."""
        # jobs inspect uses AdminAPI.get_job; None means "not found"
        mock_admin_api.get_job.return_value = None

        with mock_cli_context(mock_admin_api):
            result = jobs_cli(["--config", "test.py", "jobs", "inspect", "99999"])

            assert result.exit_code == 1
            mock_admin_api.get_job.assert_called_once_with(99999)
            assert "Job 99999 not found" in result.output + result.stderr
