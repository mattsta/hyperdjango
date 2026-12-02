#!/usr/bin/env python3
"""The doctor refuses process-local authorities when several processes serve.

What was wrong: nothing knew how many server processes an application ran,
and nothing knew which of its authorities kept their state in one process's
memory. The default rate limiter, the default cache, the in-memory session
store, the login lockout, the OAuth state set, the in-memory task queue and an
unclaimed scheduler all decide from per-process state; under N processes each
decides from its own copy — N times the rate limit, N times the guesses, a
cron job fired N times — and every process looks healthy on its own.

What the fix is: ``PROCESS_COUNT`` is the operator's statement of how many
processes share the database. Every authority implementation answers
``is_process_shared`` and the platform records it where it puts the object to
work (``process_scope.install_authority`` — once, never per request; an
implementation that does not answer cannot be installed). The
``config/process_local_authorities`` check FAILs when ``PROCESS_COUNT`` is
above one and any installed authority is process-local — from this process's
record, a running server's scrape, or ``CACHE_BACKEND='memory'`` — naming each
role, its consequence and its remedy.

This proves: each installation site records the role with the scope its
implementation declares (limiter, throttle, cache, query cache, session store,
login lockout, OAuth nonce and tokens, task queue, task scheduler — and their
shared counterparts, the job queue and job scheduler among them, which refuse
a process-local implementation); an implementation that declares nothing is refused at
installation; with one process the check passes and lists what would have to
change; with four it FAILs naming every process-local role; a role reported
only by a running server's scrape FAILs the same way; a deployment whose
authorities are all shared passes at four.

Measured peak RSS: ~140 MB.

# hyper-test: unit
"""

import asyncio

from hyperdjango.auth.db_sessions import DatabaseSessionStore
from hyperdjango.auth.oauth2 import DatabaseOAuthNonceStore, OAuth2
from hyperdjango.auth.sessions import InMemorySessionStore, SessionAuth
from hyperdjango.cache import LocMemCache, set_cache
from hyperdjango.database import Database
from hyperdjango.database_cache import DatabaseCache
from hyperdjango.doctor._checks_config import check_process_local_authorities
from hyperdjango.doctor._registry import CheckStatus, DoctorContext
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.process_scope import (
    PROCESS_SHARED_ROLES,
    AuthorityRole,
    install_authority,
    installed_authorities,
    process_local_authorities,
    reset_installed_authorities,
)
from hyperdjango.query_cache import QueryCacheManager
from hyperdjango.ratelimit import (
    DatabaseRateLimitBackend,
    InMemoryRateLimitBackend,
    RateLimitMiddleware,
)
from hyperdjango.rest import AnonRateThrottle
from hyperdjango.tasks import TaskQueue, TaskScheduler
from hyperdjango.testkit import check, finish, override_setting, run_main


def scopes() -> dict[AuthorityRole, set[bool]]:
    out: dict[AuthorityRole, set[bool]] = {}
    for entry in installed_authorities():
        out.setdefault(entry.role, set()).add(entry.process_shared)
    return out


def verdict(process_count: int, ctx: DoctorContext | None = None):
    with (
        override_setting("PROCESS_COUNT", process_count),
        override_setting("CACHE_BACKEND", "database"),
    ):
        return check_process_local_authorities(ctx or DoctorContext())[0]


def test_sites_record_their_scope() -> None:
    print("\n── every site records its role and scope ──")
    reset_installed_authorities()
    RateLimitMiddleware()
    AnonRateThrottle()
    set_cache(LocMemCache())
    asyncio.run(QueryCacheManager(backend=LocMemCache()).set("k", [1], 60))
    SessionAuth(secret="k" * 32, store=InMemorySessionStore())
    OAuth2(secret="s" * 32)
    queue = TaskQueue(workers=1)
    queue.start()
    queue.stop(drain=False)
    scheduler = TaskScheduler(queue)
    scheduler.start()
    scheduler.stop()
    got = scopes()
    for role in AuthorityRole:
        if role in PROCESS_SHARED_ROLES:
            continue  # no process-local implementation exists
        check(
            f"{role.value}: recorded as process-local",
            got.get(role) == {False},
            repr(got.get(role)),
        )
    set_cache(None)

    reset_installed_authorities()
    RateLimitMiddleware(backend=DatabaseRateLimitBackend(None))
    set_cache(DatabaseCache(None))
    SessionAuth(secret="k" * 32, store=DatabaseSessionStore(), max_login_attempts=0)
    OAuth2(
        secret="s" * 32, nonce_store=DatabaseOAuthNonceStore(None), keep_tokens=False
    )
    # A job queue is a job queue and a job scheduler, process-shared (what its
    # start() installs: its jobs and schedules are rows every process shares).
    jobs = JobQueue(Database("postgresql://localhost/unused"), name="doctor")
    install_authority(AuthorityRole.JOB_QUEUE, jobs)
    install_authority(AuthorityRole.JOB_SCHEDULER, jobs)
    got = scopes()
    for role in (
        AuthorityRole.RATE_LIMIT,
        AuthorityRole.CACHE,
        AuthorityRole.SESSION_STORE,
        AuthorityRole.OAUTH_NONCE,
        AuthorityRole.JOB_QUEUE,
        AuthorityRole.JOB_SCHEDULER,
    ):
        check(
            f"{role.value}: shared counterpart recorded as shared",
            got.get(role) == {True},
            repr(got.get(role)),
        )
    check(
        "no lockout and no token store are installed when turned off",
        AuthorityRole.LOGIN_LOCKOUT not in got
        and AuthorityRole.OAUTH_TOKENS not in got,
        repr(got),
    )
    set_cache(None)


def test_per_process_by_design() -> None:
    print("\n── a per-process queue and scheduler say so ──")
    reset_installed_authorities()
    queue = TaskQueue(workers=1, per_process=True)
    queue.start()
    queue.stop(drain=False)
    scheduler = TaskScheduler(queue, per_process=True)
    scheduler.start()
    scheduler.stop()
    check(
        "the queue and the scheduler say where their state lives -- this "
        "process -- and the flag as given, apart",
        queue.is_process_shared is False
        and scheduler.is_process_shared is False
        and queue.per_process is True
        and scheduler.per_process is True,
    )
    entries = {e.role: e for e in installed_authorities()}
    local = {e.role for e in process_local_authorities()}
    for role in (AuthorityRole.TASK_QUEUE, AuthorityRole.TASK_SCHEDULER):
        entry = entries.get(role)
        check(
            f"{role.value}: recorded process-local AND per-process by design, so "
            "correct under N processes",
            entry is not None
            and entry.process_shared is False
            and entry.per_process is True
            and role not in local,
            repr(entry),
        )
    check(
        "with four processes the doctor passes them",
        verdict(4).status.name == "PASS",
        verdict(4).message,
    )


def test_undeclared_refused() -> None:
    print("\n── an implementation that does not say is refused ──")

    class Unsaid:
        def check_and_increment(self, key, max_requests, window, increment=1):
            return True, max_requests, window

    try:
        RateLimitMiddleware(backend=Unsaid())
        check("an undeclared limiter backend is refused", False)
    except AttributeError as exc:
        check(
            "an undeclared limiter backend is refused",
            "is_process_shared" in str(exc),
            str(exc),
        )


def test_job_roles_are_shared_by_construction() -> None:
    print("\n── a job role refuses a process-local implementation ──")

    class LocalQueue:
        is_process_shared = False

    for role in PROCESS_SHARED_ROLES:
        try:
            install_authority(role, LocalQueue())
            check(f"{role.value}: a process-local implementation is refused", False)
        except ValueError as exc:
            check(
                f"{role.value}: a process-local implementation is refused",
                "process-shared by construction" in str(exc),
                str(exc),
            )
    check(
        "the task roles and the job roles are apart",
        {r.value for r in PROCESS_SHARED_ROLES} == {"job_queue", "job_scheduler"}
        and AuthorityRole.TASK_QUEUE not in PROCESS_SHARED_ROLES
        and AuthorityRole.TASK_SCHEDULER not in PROCESS_SHARED_ROLES,
    )


def test_verdicts() -> None:
    print("\n── the verdict ──")
    reset_installed_authorities()
    check("nothing installed passes", verdict(4).status == CheckStatus.PASS)

    RateLimitMiddleware(backend=InMemoryRateLimitBackend())
    SessionAuth(secret="k" * 32, store=InMemorySessionStore())
    one = verdict(1)
    check("one process passes", one.status == CheckStatus.PASS, one.message)
    check(
        "and lists what would have to change",
        "rate_limit" in one.detail and "session_store" in one.detail,
        one.detail,
    )
    four = verdict(4)
    check("four processes FAIL", four.status == CheckStatus.FAIL, four.message)
    for role in ("rate_limit", "session_store", "login_lockout"):
        check(f"the FAIL names {role}", role in four.message, four.message)
    check(
        "the FAIL says what goes wrong and what to use",
        "N times the configured rate" in four.detail
        and "DatabaseRateLimitBackend" in four.hint,
        four.detail,
    )

    reset_installed_authorities()
    scraped = DoctorContext(
        metrics_status=200,
        metrics_text='hyperdjango_process_local_authorities{role="task_scheduler"} 1\n'
        'hyperdjango_process_local_authorities{role="cache"} 0\n',
    )
    from_scrape = verdict(3, scraped)
    check(
        "a role only the running server reports FAILs too",
        from_scrape.status == CheckStatus.FAIL
        and "task_scheduler" in from_scrape.message
        and "cache" not in from_scrape.message,
        from_scrape.message,
    )

    with (
        override_setting("PROCESS_COUNT", 2),
        override_setting("CACHE_BACKEND", "memory"),
    ):
        memory = check_process_local_authorities(DoctorContext())[0]
    check(
        "CACHE_BACKEND='memory' FAILs under several processes",
        memory.status == CheckStatus.FAIL and "cache" in memory.message,
        memory.message,
    )

    RateLimitMiddleware(backend=DatabaseRateLimitBackend(None))
    SessionAuth(secret="k" * 32, store=DatabaseSessionStore(), max_login_attempts=0)
    shared = verdict(4)
    check(
        "all-shared authorities pass at four",
        shared.status == CheckStatus.PASS,
        shared.message,
    )


def main() -> bool:
    test_sites_record_their_scope()
    test_per_process_by_design()
    test_undeclared_refused()
    test_job_roles_are_shared_by_construction()
    test_verdicts()
    reset_installed_authorities()
    return finish()


if __name__ == "__main__":
    run_main(main)
