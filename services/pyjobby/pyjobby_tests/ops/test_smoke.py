"""The baseline the rest of tests/ops builds on: a real fleet works.

OPERATIONS.md's opening promises, verified with real processes: the
documented commands start a working fleet, a job flows through it, and
``hyper jobs doctor`` reports the documented lines and exit code.
"""

from __future__ import annotations

import pytest
from hyperdjango.jobs import schema
from hyperdjango.jobs.client import JobClient

from pyjobby_tests.conftest import wait_for_job_state
from pyjobby_tests.ops.conftest import registered_workers, wait_until
from pyjobby_tests.utils.cli import doctor_findings

pytestmark = [pytest.mark.ops, pytest.mark.slow, pytest.mark.e2e]


class TestFleetSmoke:
    async def test_fleet_runs_a_job_and_doctor_reports_healthy(
        self, fleet, admin, db_pool, unique_queue
    ):
        fleet.monitor()
        fleet.worker(unique_queue)

        await wait_until(
            lambda: registered_workers(db_pool, unique_queue),
            describe="worker registered",
            timeout=30,
        )

        client = JobClient(db_pool)
        job_id = await client.enqueue(
            "pyjobby_tests.dxe_jobs.OkJob", queue=unique_queue, x=21
        )
        row = await wait_for_job_state(db_pool, job_id, ("finished",), timeout=30)
        assert row["result"] == {"doubled": 42}

        report = admin("doctor", "--json")
        assert report.returncode == 0, report.stdout + report.stderr
        found = doctor_findings(report.stdout)
        assert found["database"].pair == ("PASS", "database connected")
        assert found["schema"].status == "PASS"
        assert found["schema"].message.startswith("schema installed")
        assert found["triggers"].pair == (
            "PASS",
            f"all schema triggers present ({len(schema.TRIGGERS)})",
        )
        assert found["notify_queue"].status == "PASS"
        assert found["workers"].status == "PASS"
        assert "live worker" in found["workers"].message
        assert found["dead_letters"].pair == ("PASS", "no dead-lettered jobs")
