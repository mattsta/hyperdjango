"""A background task acts inside the tenant of the code that enqueued it.

# hyper-test: db_isolated

Run: uv run hyper-test tasks_tenant_propagation

What was wrong
--------------
``TaskMessage`` carried no tenant, and the worker ran every task in a copy of
its own context. A task enqueued by an organization-scoped request therefore
ran with no tenant at all: ``Project.objects.all()`` inside it was unscoped, or
returned nothing under ``TENANT_STRICT``. Retries, ``TaskGroup`` members and a
replayed dead letter lost it the same way.

Worse, the worker's own context was not clean. On the free-threaded build a new
thread inherits a copy of the context that started it, and the queue starts its
workers on the first ``.delay()`` — normally inside a request. That request's
tenant (and span, locale, anything in a ContextVar) became the baseline every
later task was copied from, so an unrelated task, or a scheduled one, ran as
whichever tenant happened to start the pool.

What this proves
----------------
A tenant-scoped query inside a task sees exactly the enqueuing organization's
rows; ``tenant=None`` runs unscoped (and fails closed on a scoped model);
``tenant=ref`` names one; the tenant holds on every retry attempt, for each
``TaskGroup`` member, on the dead letter and through its replay; scheduled runs
are unscoped unless the schedule names a tenant; hundreds of tasks from eight
tenants interleaved on one worker pool each see only their own; a ContextVar
set where the queue was started does not reach a later task; the enqueuer's
span is the task's active span; a non-``TenantRef`` ``tenant=`` is refused.

Peak RSS: 93 MB measured — a few dozen rows, a few hundred tiny tasks.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import threading
from typing import ClassVar

from hyperdjango.database import Database, set_db
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.tasks import (
    TaskDecorator,
    TaskGroup,
    TaskQueue,
    TaskScheduler,
    TaskState,
    _task_queue,
)
from hyperdjango.telemetry import context as span_context
from hyperdjango.telemetry.context import SpanContext
from hyperdjango.tenancy import (
    TenantKind,
    TenantMixin,
    TenantRef,
    get_tenant,
    tenant_context,
)
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

ORG = TenantKind.ORGANIZATION
# How long a wait for a task's result may take before it counts as lost.
RESULT_TIMEOUT = 30.0


class TaskOrgRow(TenantMixin, Model):
    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    class Meta:
        table = "test_task_org_rows"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=100)


ROWS: dict[int, list[str]] = {
    1: ["alpha-1", "beta-1"],
    2: ["gamma-2"],
    3: ["delta-3", "eps-3", "zeta-3"],
}


def _org(tenant_id: int, slug: str = "") -> TenantRef:
    return TenantRef(tenant_id, (tenant_id, 100), ORG, slug)


def _enter(ref: TenantRef):
    return tenant_context(ref.tenant_id, ref.hierarchy, ref.kind, ref.slug)


# ── task bodies ────────────────────────────────────────────────────────────


async def _scoped_titles() -> tuple[TenantRef | None, list[str]]:
    rows = await TaskOrgRow.objects.all()
    return get_tenant(), sorted(r.title for r in rows)


def _whoami() -> TenantRef | None:
    return get_tenant()


async def _whoami_async() -> TenantRef | None:
    await asyncio.sleep(0)
    return get_tenant()


# ── scoped query ───────────────────────────────────────────────────────────


def test_scoped_query_sees_enqueuers_rows(q: TaskQueue) -> None:
    job = TaskDecorator(_scoped_titles, task_queue=q)
    for tid, titles in ROWS.items():
        ref = _org(tid, f"org-{tid}")
        with _enter(ref):
            handle = job.delay()
        seen, got = handle.result(timeout=RESULT_TIMEOUT)
        check(f"task enqueued in org {tid} ran inside it", seen == ref, str(seen))
        check(
            f"scoped query in org {tid}'s task sees only its rows",
            got == sorted(titles),
            str(got),
        )


def test_explicit_none_is_unscoped(q: TaskQueue) -> None:
    job = TaskDecorator(_scoped_titles, task_queue=q)
    with _enter(_org(1)):
        handle = job.delay(tenant=None)
    seen, got = handle.result(timeout=RESULT_TIMEOUT)
    check("tenant=None runs with no tenant", seen is None, str(seen))
    check("tenant=None on a scoped model fails closed", got == [], str(got))


def test_explicit_ref_names_tenant(q: TaskQueue) -> None:
    job = TaskDecorator(_scoped_titles, task_queue=q)
    ref = _org(3, "named")
    with _enter(_org(1)):
        handle = job.delay(tenant=ref)
    seen, got = handle.result(timeout=RESULT_TIMEOUT)
    check("tenant=ref overrides the enqueuer's tenant", seen == ref, str(seen))
    check("tenant=ref query sees that tenant's rows", got == ROWS[3], str(got))


def test_non_ref_tenant_refused(q: TaskQueue) -> None:
    job = TaskDecorator(_whoami, task_queue=q)
    refused = ""
    try:
        job.delay(tenant=3)
    except TypeError as exc:
        refused = str(exc)
    check("tenant=<int> is refused by name", "TenantRef" in refused, refused)


# ── retry, group, dead letters ──────────────────────────────────────────────────────


def test_retry_keeps_tenant(q: TaskQueue) -> None:
    attempts: list[TenantRef | None] = []

    def flaky() -> TenantRef | None:
        attempts.append(get_tenant())
        if len(attempts) < 3:
            raise ConnectionError("transient")
        return get_tenant()

    job = TaskDecorator(flaky, task_queue=q, max_attempts=4, retry_delay_seconds=0.01)
    ref = _org(2, "retry")
    with _enter(ref):
        handle = job.delay()
    final = handle.result(timeout=RESULT_TIMEOUT)
    check("retried task ran three attempts", len(attempts) == 3, str(attempts))
    check(
        "every retry attempt ran inside the enqueuer's tenant",
        attempts == [ref, ref, ref],
        str(attempts),
    )
    check("final attempt returned the enqueuer's tenant", final == ref, str(final))


def test_group_members_keep_tenant(q: TaskQueue) -> None:
    job = TaskDecorator(_whoami_async, task_queue=q)
    group = TaskGroup()
    expected: list[TenantRef | None] = []
    for tid in (1, 2, 3):
        ref = _org(tid)
        with _enter(ref):
            group.add(job)
        expected.append(ref)
    with _enter(_org(1)):
        group.add(job, tenant=None)
    expected.append(None)
    results = group.run(timeout=RESULT_TIMEOUT)
    got = [r.result for r in results]
    check(
        "each TaskGroup member ran inside the tenant it was added under",
        got == expected,
        str(got),
    )
    check(
        "every group member succeeded",
        all(r.state is TaskState.FINISHED for r in results),
    )


def test_dead_letter_records_and_replays_tenant() -> None:
    # The replay goes through the module queue (TaskDeadLetters.replay enqueues
    # there), so this test runs on it.
    calls: list[TenantRef | None] = []

    def fails_once() -> TenantRef | None:
        calls.append(get_tenant())
        if len(calls) == 1:
            raise RuntimeError("permanent the first time")
        return get_tenant()

    job = TaskDecorator(fails_once, max_attempts=1)
    ref = _org(3, "dlq")
    with _enter(ref):
        handle = job.delay()
    with contextlib.suppress(RuntimeError):
        handle.result(timeout=RESULT_TIMEOUT)
    letters = [
        dl for dl in _task_queue.dead_letters.peek(100) if dl.task_id == handle.task_id
    ]
    check("failed task became a dead letter", len(letters) == 1)
    if not letters:
        return
    check(
        "dead letter records the task's tenant",
        letters[0].tenant == ref,
        str(letters[0].tenant),
    )
    replay = _task_queue.dead_letters.replay(handle.task_id)
    check("dead letter replay was enqueued", replay is not None)
    if replay is None:
        return
    # Replayed from outside any tenant: the letter, not the caller, decides.
    replayed = replay.result(timeout=RESULT_TIMEOUT)
    check(
        "dead letter replay runs inside the recorded tenant",
        replayed == ref,
        str(replayed),
    )


# ── scheduler ──────────────────────────────────────────────────────────────


def test_scheduled_runs_have_no_inherited_tenant(q: TaskQueue) -> None:
    seen: dict[str, TenantRef | None] = {}
    fired: dict[str, threading.Event] = {
        "unscoped": threading.Event(),
        "named": threading.Event(),
    }

    def record(label: str) -> None:
        seen.setdefault(label, get_tenant())
        fired[label].set()

    job = TaskDecorator(record, task_queue=q)
    scheduler = TaskScheduler(task_queue=q)
    named = _org(2, "cron")
    # Added and started from inside a request's tenant: the schedule must not
    # pick that tenant up.
    with _enter(_org(1)):
        scheduler.add(job, every_seconds=0.05, args=("unscoped",))
        scheduler.add(job, every_seconds=0.05, args=("named",), tenant=named)
        scheduler.start()
    try:
        for label, event in fired.items():
            check(f"scheduled job {label} fired", event.wait(RESULT_TIMEOUT))
    finally:
        scheduler.stop()
    check(
        "a scheduled run with no tenant named is unscoped",
        seen.get("unscoped", "missing") is None,
        str(seen.get("unscoped", "missing")),
    )
    check(
        "a schedule's named tenant is the run's tenant",
        seen.get("named") == named,
        str(seen.get("named")),
    )


# ── concurrency ────────────────────────────────────────────────────────────

TENANTS = 8
TASKS_PER_TENANT = 40


def test_interleaved_tenants_never_cross() -> None:
    q = TaskQueue(workers=8, max_queue_size=TENANTS * TASKS_PER_TENANT * 2)
    sync_job = TaskDecorator(_whoami, task_queue=q)
    async_job = TaskDecorator(_whoami_async, task_queue=q)
    placed: list[tuple[TenantRef | None, object]] = []
    placed_lock = threading.Lock()
    start = threading.Barrier(TENANTS)

    def enqueue_as(tid: int) -> None:
        ref = _org(tid, f"c{tid}")
        start.wait()
        mine: list[tuple[TenantRef | None, object]] = []
        with _enter(ref):
            for i in range(TASKS_PER_TENANT):
                job = async_job if i % 2 else sync_job
                if i % 10 == 9:
                    mine.append((None, job.delay(tenant=None)))
                else:
                    mine.append((ref, job.delay()))
        with placed_lock:
            placed.extend(mine)

    threads = [
        threading.Thread(target=enqueue_as, args=(tid,), name=f"enq-{tid}")
        for tid in range(1, TENANTS + 1)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    try:
        wrong = []
        for expected, handle in placed:
            got = handle.result(timeout=RESULT_TIMEOUT)
            if got != expected:
                wrong.append((expected, got))
        check(
            "all interleaved tasks were enqueued",
            len(placed) == TENANTS * TASKS_PER_TENANT,
            str(len(placed)),
        )
        check(
            "no task ever saw another tenant's context",
            wrong == [],
            str(wrong[:5]),
        )
    finally:
        q.stop()


# ── the worker's own context ───────────────────────────────────────────────

_PROBE: contextvars.ContextVar[str] = contextvars.ContextVar(
    "task_tenant_probe", default="clean"
)


def _read_probe() -> str:
    return _PROBE.get()


def test_starting_context_does_not_become_baseline() -> None:
    q = TaskQueue(workers=2)
    job = TaskDecorator(_read_probe, task_queue=q)
    whoami = TaskDecorator(_whoami, task_queue=q)
    try:
        # The FIRST delay starts the workers, from inside this context.
        token = _PROBE.set("starting-request")
        try:
            with _enter(_org(5)):
                first = job.delay()
                first.result(timeout=RESULT_TIMEOUT)
        finally:
            _PROBE.reset(token)
        later = job.delay().result(timeout=RESULT_TIMEOUT)
        later_tenant = whoami.delay().result(timeout=RESULT_TIMEOUT)
        check(
            "a ContextVar set where the queue started does not reach a later task",
            later == "clean",
            later,
        )
        check(
            "the starting request's tenant does not reach a later task",
            later_tenant is None,
            str(later_tenant),
        )
    finally:
        q.stop()


# ── trace context ──────────────────────────────────────────────────────────


def _active_span() -> SpanContext | None:
    return span_context.current()


def test_span_is_carried(q: TaskQueue) -> None:
    job = TaskDecorator(_active_span, task_queue=q)
    span = SpanContext(0xABC, 0xDEF, 77, 0, True)
    token = span_context.set(span)
    try:
        handle = job.delay()
    finally:
        span_context.reset(token)
    got = handle.result(timeout=RESULT_TIMEOUT)
    check("the enqueuer's span is the task's active span", got == span, str(got))
    bare = job.delay().result(timeout=RESULT_TIMEOUT)
    check("a task enqueued with no span has none", bare is None, str(bare))


# ── driver ─────────────────────────────────────────────────────────────────


async def _run_all() -> None:
    db = Database(DB_URL, max_size=16)
    await db.connect()
    set_db(db)
    try:
        await create_table_for_model(TaskOrgRow, db=db, drop=True)
        for tid, titles in ROWS.items():
            with _enter(_org(tid)):
                for title in titles:
                    await TaskOrgRow(title=title).save()
        # The tests below block this loop on task results; the tasks run on
        # the workers' own loops, so nothing here waits on this one.
        q = TaskQueue(workers=4)
        try:
            test_scoped_query_sees_enqueuers_rows(q)
            test_explicit_none_is_unscoped(q)
            test_explicit_ref_names_tenant(q)
            test_non_ref_tenant_refused(q)
            test_retry_keeps_tenant(q)
            test_group_members_keep_tenant(q)
            test_scheduled_runs_have_no_inherited_tenant(q)
            test_span_is_carried(q)
        finally:
            q.stop()
        try:
            test_dead_letter_records_and_replays_tenant()
        finally:
            _task_queue.stop()
        test_interleaved_tenants_never_cross()
        test_starting_context_does_not_become_baseline()
    finally:
        await db.execute("DROP TABLE IF EXISTS test_task_org_rows CASCADE")
        await db.disconnect()


def main() -> bool:
    asyncio.run(_run_all())
    return finish()


if __name__ == "__main__":
    run_main(main)
