"""A FUNCTION job declares the class settings a Job subclass declares.

``@job(...)`` on a ``def`` takes the five retry settings (``max_attempts``,
``retry_strategy``, ``retry_delay_seconds``, ``max_retry_delay_seconds``,
``retry_backoff``), ``timeout_seconds``, ``retry_on`` and ``idempotent``, sets
them on the generated class and has ``Job.__init_subclass__`` check them
exactly as a class's own:

- the job's own budget, retry filter and deadline apply to every run of it --
  an enqueue that names none (``run_inline``'s single attempt is its default);
- a setting that is no policy is refused at the decorator, by name, as on a
  class; ``retry_on`` and ``idempotent`` are now checked on a class too;
- naming them on ``@job`` for a CLASS is refused (the class declares them).
"""

from __future__ import annotations

import asyncio

import pytest
from hyperdjango.database import Database
from hyperdjango.jobs import Job, JobFailedError, job
from hyperdjango.jobs.enqueue_rules import WORKER_TIMEOUT
from hyperdjango.jobs.retry_strategies import RetryPolicy
from hyperdjango.jobs.testing import run_inline

#: Attempts each flaky task made, by job: what the worker ran.
TRIES: dict[str, int] = {}


def _try(name: str) -> int:
    TRIES[name] = TRIES.get(name, 0) + 1
    return TRIES[name]


@job(
    name="fjs_flaky",
    max_attempts=3,
    retry_strategy="fixed",
    retry_delay_seconds=0,
)
async def flaky(token: str) -> str:
    if _try(f"fjs_flaky:{token}") < 3:
        raise ConnectionError("not yet")
    return f"done {token}"


@job(name="fjs_flaky_undeclared")
async def flaky_undeclared(token: str) -> str:
    if _try(f"fjs_flaky_undeclared:{token}") < 3:
        raise ConnectionError("not yet")
    return f"done {token}"


@job(name="fjs_filtered", max_attempts=5, retry_on=(KeyError,), retry_delay_seconds=0)
async def filtered(token: str) -> None:
    _try(f"fjs_filtered:{token}")
    raise ValueError("a bug, not a transient failure")


@job(name="fjs_deadline", timeout_seconds=1, idempotent=False)
async def deadline() -> None:
    # Work that never ends on its own: the declared deadline is the only
    # thing that can end this run, whatever the host's speed.
    await asyncio.Event().wait()


def test_the_settings_are_the_generated_classs_checked_settings():
    assert flaky.max_attempts == 3
    assert flaky.retry_policy == RetryPolicy(0.0, None, None, "fixed", 3)
    assert filtered.retry_on == (KeyError,)
    assert deadline.timeout_seconds == 1 and deadline.idempotent is False
    # left out, each is the Job default: nothing declared
    assert flaky_undeclared.timeout_seconds is WORKER_TIMEOUT
    assert flaky_undeclared.retry_on is None and flaky_undeclared.idempotent is True
    assert flaky_undeclared.retry_policy == Job.retry_policy


async def test_the_declared_budget_retries_a_function_job(database: Database):
    assert await run_inline(flaky, using=database, token="a") == "done a"
    assert TRIES["fjs_flaky:a"] == 3


async def test_without_a_declared_budget_the_inline_worker_default_applies(
    database: Database,
):
    with pytest.raises(JobFailedError, match="not yet"):
        await run_inline(flaky_undeclared, using=database, token="a")
    assert TRIES["fjs_flaky_undeclared:a"] == 1


async def test_retry_on_dead_letters_a_failure_outside_it_at_once(database: Database):
    with pytest.raises(
        JobFailedError, match=r"ValueError is not in retry_on \(KeyError\)"
    ):
        await run_inline(filtered, using=database, token="a")
    assert TRIES["fjs_filtered:a"] == 1


async def test_the_declared_timeout_bounds_the_function_job(database: Database):
    with pytest.raises(JobFailedError, match="timed out|timeout"):
        await run_inline(deadline, using=database)


@pytest.mark.parametrize(
    ("settings", "error", "named"),
    [
        ({"retry_backoff": 0.5}, ValueError, "retry_backoff"),
        ({"retry_delay_seconds": -1}, ValueError, "retry_delay_seconds"),
        ({"retry_strategy": "sometimes"}, ValueError, "sometimes"),
        ({"max_attempts": -1}, ValueError, "max_attempts"),
        ({"max_attempts": True}, TypeError, "max_attempts"),
        ({"timeout_seconds": 0}, ValueError, "timeout_seconds"),
        ({"retry_on": [KeyError]}, TypeError, "retry_on"),
        ({"retry_on": (int,)}, TypeError, "retry_on"),
        ({"retry_on": ()}, TypeError, "retry_on"),
        ({"idempotent": "no"}, TypeError, "idempotent"),
    ],
)
def test_a_setting_that_is_no_policy_is_refused_by_name(
    settings: dict[str, object], error: type[Exception], named: str
):
    with pytest.raises(error, match=named):

        @job(**settings)  # type: ignore[arg-type]
        async def refused() -> None: ...


def test_naming_the_settings_on_a_class_is_refused():
    with pytest.raises(TypeError, match="declare max_attempts, retry_on as class"):

        @job(max_attempts=2, retry_on=(KeyError,))
        class Declared(Job):
            async def task(self) -> None: ...


def test_a_class_retry_on_and_idempotent_are_checked_when_it_is_defined():
    with pytest.raises(TypeError, match=r"BadFilter\.retry_on"):

        class BadFilter(Job):
            retry_on = KeyError  # type: ignore[assignment]

    with pytest.raises(TypeError, match=r"BadIdempotent\.idempotent is a bool"):

        class BadIdempotent(Job):
            idempotent = 0  # type: ignore[assignment]
