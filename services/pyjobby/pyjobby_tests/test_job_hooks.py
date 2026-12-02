"""Job lifecycle hooks: `Job.on_success`, `on_retry`, `on_failure`.

A job class overrides them (a function job takes them from `@job(...)`), and
the worker calls the one its outcome names AFTER that outcome is recorded --
so a hook can never change it -- in the job's own tenant and trace context,
an `async def` hook on the worker's loop and a `def` one on a job thread.
What a hook raises (or a hook that overruns `hook_timeout_seconds`) is logged and
counted, and the worker carries on. A cancel fires none: it is the
operator's decision, not an outcome of the job's work -- the breaker does not
count it either.

The worker is driven one job at a time through its own `_process` on a
claimed row (the claim is the worker's statement, `utils.claims`), so each
hook's firing is a fact of the call that just returned, not of a poll.

Measured peak RSS: 200 MB (one Database, a handful of rows per test).
"""

from __future__ import annotations

import asyncio
import datetime
import threading
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import pytest
import pytest_asyncio
from hyperdjango.database import Database
from hyperdjango.jobs import Job, job
from hyperdjango.jobs.client import JobClient
from hyperdjango.jobs.pj import Worker
from hyperdjango.tenancy import TenantKind, TenantRef, get_tenant

from .utils.claims import claim_once

pytestmark = pytest.mark.asyncio

MODULE = "pyjobby_tests.test_job_hooks"

#: The tenant every job here is enqueued in: a hook must see it.
TENANT = TenantRef(42, (7,), TenantKind.ORGANIZATION, "acme")


@dataclass(frozen=True, slots=True)
class Seen:
    """One hook call, as the hook itself saw it."""

    hook: str
    token: str
    args: tuple[str, ...]
    tenant: TenantRef | None
    on_loop_thread: bool


#: Every hook call in this process, in order. Appended from the worker's loop
#: and from job threads; read by the test after the call that fired it.
SEEN: list[Seen] = []

#: The thread the test's event loop (and so the worker driven on it) runs on.
LOOP_THREAD: list[int] = []


def seen(token: str) -> list[Seen]:
    return [s for s in SEEN if s.token == token]


def record(hook: str, token: str, *args: str) -> None:
    SEEN.append(
        Seen(
            hook,
            token,
            args,
            get_tenant(),
            threading.get_ident() in LOOP_THREAD,
        )
    )


class HookedJob(Job):
    """Succeeds with `{"token": token}` -- or raises, `fail=True` -- with
    every hook overridden as `async def`."""

    async def task(self, token: str, fail: bool = False) -> dict[str, str]:
        if fail:
            raise ValueError(f"boom {token}")
        return {"token": token}

    async def on_success(self, result: dict[str, str]) -> None:
        record("on_success", self.job["kwargs"]["token"], repr(result))

    async def on_retry(
        self, error: BaseException, attempt: int, delay: datetime.timedelta
    ) -> None:
        record(
            "on_retry",
            self.job["kwargs"]["token"],
            repr(error),
            str(attempt),
            type(delay).__name__,
        )

    async def on_failure(self, error: BaseException) -> None:
        record("on_failure", self.job["kwargs"]["token"], repr(error))


class SyncHookedJob(Job):
    """The same with synchronous hooks, which run on a job thread."""

    async def task(self, token: str, fail: bool = False) -> str:
        if fail:
            raise ValueError(f"boom {token}")
        return token

    def on_success(self, result: str) -> None:
        record("on_success", self.job["kwargs"]["token"], result)

    def on_failure(self, error: BaseException) -> None:
        record("on_failure", self.job["kwargs"]["token"], repr(error))


class RaisingHookJob(Job):
    """Hooks that record their call, then raise."""

    async def task(self, token: str, fail: bool = False) -> str:
        if fail:
            raise ValueError(f"boom {token}")
        return token

    async def on_success(self, result: str) -> None:
        record("on_success", self.job["kwargs"]["token"])
        raise RuntimeError("the success hook broke")

    def on_failure(self, error: BaseException) -> None:
        record("on_failure", self.job["kwargs"]["token"])
        raise RuntimeError("the failure hook broke")


class HangingHookJob(Job):
    """A success hook that never returns on its own: the bound ends it."""

    hook_timeout_seconds = 0.05

    async def task(self, token: str) -> str:
        return token

    async def on_success(self, result: str) -> None:
        record("on_success", self.job["kwargs"]["token"], "started")
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            record("on_success", self.job["kwargs"]["token"], "stopped")
            raise


class UnstorableResultJob(Job):
    """Succeeds with a result JSON cannot hold: dead-lettered, not retried."""

    async def task(self, token: str) -> set[str]:
        return {token}

    async def on_success(self, result: set[str]) -> None:
        record("on_success", self.job["kwargs"]["token"])

    async def on_failure(self, error: BaseException) -> None:
        record("on_failure", self.job["kwargs"]["token"], type(error).__name__)


def function_succeeded(result: dict[str, str]) -> None:
    record("on_success", result["token"], repr(result))


async def function_failed(error: BaseException) -> None:
    record("on_failure", str(error).removeprefix("boom "), type(error).__name__)


@job(on_success=function_succeeded, on_failure=function_failed)
async def hooked_function(token: str, fail: bool = False) -> dict[str, str]:
    if fail:
        raise ValueError(f"boom {token}")
    return {"token": token}


@pytest_asyncio.fixture
async def worker(
    database: Database, installed_schema: str, worker_params: dict[str, Any]
) -> AsyncIterator[Worker]:
    """A Worker on the test's Database whose loop is the test's: tests
    hand it claimed rows one at a time. Its job threads are shut down after."""
    LOOP_THREAD[:] = [threading.get_ident()]
    system = Worker(database_url=installed_schema, database=database, **worker_params)
    try:
        yield system
    finally:
        system.stop = True
        if system._threads is not None:
            system._threads.shutdown(wait=True)


async def run_one(
    worker: Worker,
    client: JobClient,
    queue: str,
    job_name: str,
    *,
    max_attempts: int = 3,
    **kwargs: str | bool,
) -> tuple[int, str]:
    """Enqueue one job in TENANT, claim it, and drive it through the worker:
    its id and the state its outcome left it in."""
    job_id = await client.enqueue(
        job_name,
        queue=queue,
        tenant=TENANT,
        max_attempts=max_attempts,
        **kwargs,
    )
    claimed = await claim_once(client.db, queue)
    assert claimed is not None and claimed["id"] == job_id
    await worker._process(dict(claimed))
    state: str = await client.db.query_val(
        "SELECT state FROM jorb WHERE id = $1", job_id
    )
    return job_id, state


def new_token() -> str:
    return uuid.uuid4().hex


class TestEachHookFiresOnce:
    async def test_success(self, worker, client, unique_queue):
        token = new_token()
        _, state = await run_one(
            worker, client, unique_queue, f"{MODULE}.HookedJob", token=token
        )
        assert state == "finished"
        assert seen(token) == [
            Seen("on_success", token, (repr({"token": token}),), TENANT, True)
        ]

    async def test_retry(self, worker, client, unique_queue):
        token = new_token()
        _, state = await run_one(
            worker,
            client,
            unique_queue,
            f"{MODULE}.HookedJob",
            token=token,
            fail=True,
        )
        assert state == "queued"
        assert seen(token) == [
            Seen(
                "on_retry",
                token,
                (repr(ValueError(f"boom {token}")), "1", "timedelta"),
                TENANT,
                True,
            )
        ], "the retry fired a hook other than on_retry, or not exactly once"

    async def test_final_failure_dead_letters_and_fires_on_failure(
        self, worker, client, unique_queue
    ):
        token = new_token()
        _, state = await run_one(
            worker,
            client,
            unique_queue,
            f"{MODULE}.HookedJob",
            max_attempts=1,
            token=token,
            fail=True,
        )
        assert state == "dead_lettered"
        assert seen(token) == [
            Seen(
                "on_failure",
                token,
                (repr(ValueError(f"boom {token}")),),
                TENANT,
                True,
            )
        ]

    async def test_a_retry_then_the_dead_letter(self, worker, client, unique_queue):
        """Across attempts: one on_retry per retried attempt, numbered, and
        the dead letter's on_failure last."""
        token = new_token()
        job_id = await client.enqueue(
            f"{MODULE}.HookedJob",
            queue=unique_queue,
            tenant=TENANT,
            max_attempts=2,
            token=token,
            fail=True,
        )
        for _ in range(2):
            await client.db.execute(
                "UPDATE jorb SET run_at = now() WHERE id = $1", job_id
            )
            claimed = await claim_once(client.db, unique_queue)
            assert claimed is not None
            await worker._process(dict(claimed))
        assert [(s.hook, s.args[1:2]) for s in seen(token)] == [
            ("on_retry", ("1",)),
            ("on_failure", ()),
        ]

    async def test_unstorable_success_is_a_dead_letter_and_fires_on_failure(
        self, worker, client, unique_queue
    ):
        token = new_token()
        _, state = await run_one(
            worker, client, unique_queue, f"{MODULE}.UnstorableResultJob", token=token
        )
        assert state == "dead_lettered"
        assert [(s.hook, s.args) for s in seen(token)] == [
            ("on_failure", ("ResultRefused",))
        ]


class TestSynchronousHooks:
    async def test_a_def_hook_runs_on_a_job_thread_in_the_jobs_tenant(
        self, worker, client, unique_queue
    ):
        token = new_token()
        _, state = await run_one(
            worker, client, unique_queue, f"{MODULE}.SyncHookedJob", token=token
        )
        assert state == "finished"
        assert seen(token) == [Seen("on_success", token, (token,), TENANT, False)]

        token = new_token()
        _, state = await run_one(
            worker,
            client,
            unique_queue,
            f"{MODULE}.SyncHookedJob",
            max_attempts=1,
            token=token,
            fail=True,
        )
        assert state == "dead_lettered"
        (failure,) = seen(token)
        assert (failure.hook, failure.tenant, failure.on_loop_thread) == (
            "on_failure",
            TENANT,
            False,
        )


class TestAHookCannotChangeTheOutcome:
    async def test_a_raising_success_hook_leaves_the_job_finished(
        self, worker, client, unique_queue
    ):
        token = new_token()
        job_id, state = await run_one(
            worker, client, unique_queue, f"{MODULE}.RaisingHookJob", token=token
        )
        assert [s.hook for s in seen(token)] == ["on_success"]
        assert state == "finished", "the hook's exception changed the outcome"
        assert await client.db.query_val(
            "SELECT result FROM jorb WHERE id = $1", job_id
        ) == (token)

        # ...and the worker goes on: the next job runs and fires its own hook.
        after = new_token()
        _, state = await run_one(
            worker, client, unique_queue, f"{MODULE}.HookedJob", token=after
        )
        assert state == "finished"
        assert [s.hook for s in seen(after)] == ["on_success"]

    async def test_a_raising_failure_hook_leaves_the_job_dead_lettered(
        self, worker, client, unique_queue
    ):
        token = new_token()
        _, state = await run_one(
            worker,
            client,
            unique_queue,
            f"{MODULE}.RaisingHookJob",
            max_attempts=1,
            token=token,
            fail=True,
        )
        assert [s.hook for s in seen(token)] == ["on_failure"]
        assert state == "dead_lettered"

    async def test_a_hook_past_its_timeout_is_stopped_and_the_outcome_stands(
        self, worker, client, unique_queue
    ):
        token = new_token()
        _, state = await run_one(
            worker, client, unique_queue, f"{MODULE}.HangingHookJob", token=token
        )
        assert state == "finished"
        assert [s.args for s in seen(token)] == [("started",), ("stopped",)], (
            "the hung hook was not stopped at its hook_timeout_seconds"
        )


class TestNoHookFires:
    async def test_a_cancel_fires_none(self, worker, client, unique_queue):
        token = new_token()
        job_id = await client.enqueue(
            f"{MODULE}.HookedJob", queue=unique_queue, tenant=TENANT, token=token
        )
        claimed = await claim_once(client.db, unique_queue)
        assert claimed is not None
        await client.db.execute(
            "UPDATE jorb SET cancel_requested = TRUE WHERE id = $1", job_id
        )
        await worker._process(dict(claimed))
        assert (
            await client.db.query_val("SELECT state FROM jorb WHERE id = $1", job_id)
            == "cancelled"
        )
        assert seen(token) == []

    async def test_a_superseded_attempt_fires_none(self, worker, client, unique_queue):
        """An attempt whose row moved on (an operator requeue bumped the
        epoch) records no outcome, so it reports none."""
        token = new_token()
        job_id = await client.enqueue(
            f"{MODULE}.HookedJob", queue=unique_queue, tenant=TENANT, token=token
        )
        claimed = await claim_once(client.db, unique_queue)
        assert claimed is not None
        await client.db.execute(
            "UPDATE jorb SET run_epoch = run_epoch + 1 WHERE id = $1", job_id
        )
        await worker._process(dict(claimed))
        assert seen(token) == []


class TestFunctionJobs:
    async def test_decorator_hooks_fire_without_self(
        self, worker, client, unique_queue
    ):
        token = new_token()
        _, state = await run_one(
            worker, client, unique_queue, f"{MODULE}.hooked_function", token=token
        )
        assert state == "finished"
        assert seen(token) == [
            Seen("on_success", token, (repr({"token": token}),), TENANT, False)
        ], "a def hook given to @job ran somewhere other than a job thread"

        token = new_token()
        _, state = await run_one(
            worker,
            client,
            unique_queue,
            f"{MODULE}.hooked_function",
            max_attempts=1,
            token=token,
            fail=True,
        )
        assert state == "dead_lettered"
        assert seen(token) == [
            Seen("on_failure", token, ("ValueError",), TENANT, True)
        ], "an async def hook given to @job did not run on the worker's loop"

    async def test_hooks_are_refused_on_a_class_and_must_be_callable(self):
        with pytest.raises(TypeError, match="override the Job methods"):

            @job(on_success=function_succeeded)
            class Decorated(Job):
                async def task(self) -> None:
                    return None

        with pytest.raises(TypeError, match="must be callable"):
            job(on_failure="not a function")  # type: ignore[arg-type]
