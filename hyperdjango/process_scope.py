"""Which state a deployment keeps in one process, and how many processes share it.

A handful of framework objects DECIDE something from state they hold: a rate
limiter admits or refuses from its counters, a login lockout from its record
of failures, a task circuit breaker from its failure count, a session store
answers who a cookie belongs to, a scheduler decides a tick has fired. When
that state lives in one process's memory and the deployment runs several
processes against one database, each process decides from its own copy: the
limit becomes N times the limit, a lockout N times as many guesses, a cron job
fires N times per tick, a session exists on one server and not the next.

Two facts decide whether that is happening, and each has one authority:

* **What each authority keeps.** Every implementation answers
  ``is_process_shared`` — a class attribute, or a property when the answer is
  its backend's. ``True`` means the state lives in a store every process
  reads (PostgreSQL); ``False`` means this process's memory. It is part of the
  contract, never inferred from a class name, and an implementation that does
  not answer it cannot be installed: :func:`install_authority` reads it
  directly. It says where the state lives and nothing else: a task queue or
  scheduler whose per-process state is the point (``per_process=True``) still
  answers False, and says the other fact to :func:`install_authority`
  (``per_process=``), which records both.
* **How many processes serve the application.** The ``PROCESS_COUNT`` setting —
  every server process on this host and every other one, against the same
  database. The platform cannot count processes on other hosts, so the
  operator states it; ``1`` (the default) is a single process.

Where the platform puts an authority to work — a limiter's backend, the
default cache, a session store, a started task queue — it calls
:func:`install_authority` with the ROLE the object plays. That happens once,
at configuration or start, never per request. The record is read by the
``config/process_local_authorities`` doctor check, which FAILs when
``PROCESS_COUNT`` is above one and any installed authority is process-local,
and it is published as a gauge so the doctor can read a running server's
answer from its scrape. A new implementation is covered by answering
``is_process_shared``; a new role by adding it to :class:`AuthorityRole`.
"""

import threading
from dataclasses import dataclass
from typing import Protocol

from hyperdjango.enums import StrEnum
from hyperdjango.telemetry import metrics as _tel_metrics

__all__ = [
    "PROCESS_SHARED_ROLES",
    "AuthorityRole",
    "InstalledAuthority",
    "ProcessScoped",
    "install_authority",
    "installed_authorities",
    "process_local_authorities",
    "reset_installed_authorities",
]


class AuthorityRole(StrEnum):
    """What an installed authority decides — the unit the doctor reports.

    Named by the platform's vocabulary: a TASK is in-process work
    (``hyperdjango.tasks``: ``TaskQueue``, ``TaskScheduler``), a JOB is the
    job engine's durable unit (``hyperdjango.jobs``: ``JobQueue``, its queue
    and its scheduler), so a task queue and a job queue are two roles.
    """

    RATE_LIMIT = "rate_limit"
    THROTTLE = "throttle"
    CACHE = "cache"
    QUERY_CACHE = "query_cache"
    SESSION_STORE = "session_store"
    LOGIN_LOCKOUT = "login_lockout"
    OAUTH_NONCE = "oauth_nonce"
    OAUTH_TOKENS = "oauth_tokens"
    TASK_QUEUE = "task_queue"
    TASK_SCHEDULER = "task_scheduler"
    JOB_QUEUE = "job_queue"
    JOB_SCHEDULER = "job_scheduler"


#: The roles whose every implementation keeps its state in PostgreSQL: a job
#: queue's jobs and a job scheduler's ticks are rows every process shares, so
#: no process-local implementation of either exists, none may be installed,
#: and neither has a consequence or a remedy below.
PROCESS_SHARED_ROLES: frozenset[AuthorityRole] = frozenset(
    {AuthorityRole.JOB_QUEUE, AuthorityRole.JOB_SCHEDULER}
)


#: What each role does wrong when N processes each hold their own copy, in the
#: words an operator needs to decide what to change (every role but
#: :data:`PROCESS_SHARED_ROLES`).
ROLE_CONSEQUENCES: frozendict[AuthorityRole, str] = frozendict(
    {
        AuthorityRole.RATE_LIMIT: (
            "each process counts its own requests, so the limit admits N times "
            "the configured rate"
        ),
        AuthorityRole.THROTTLE: (
            "each process counts its own requests, so a REST throttle admits N "
            "times the configured rate"
        ),
        AuthorityRole.CACHE: (
            "a delete or overwrite in one process leaves the old value served by "
            "every other process"
        ),
        AuthorityRole.QUERY_CACHE: (
            "a write in one process does not invalidate the others' cached "
            "query results, which are served stale for their TTL"
        ),
        AuthorityRole.SESSION_STORE: (
            "a session created by one process does not exist in the others, so "
            "users are signed out whenever a request lands elsewhere"
        ),
        AuthorityRole.LOGIN_LOCKOUT: (
            "each process records its own failed logins, so a lockout allows N "
            "times as many guesses"
        ),
        AuthorityRole.OAUTH_NONCE: (
            "each process remembers only the OAuth states it consumed, so a state "
            "can be replayed once against every other process"
        ),
        AuthorityRole.OAUTH_TOKENS: (
            "provider tokens stored at login exist only in the process that "
            "handled the callback"
        ),
        AuthorityRole.TASK_QUEUE: (
            "the queue, its circuit breakers, per-user limits and dead letters "
            "are per process: limits are N times the setting and a crash loses "
            "every queued task"
        ),
        AuthorityRole.TASK_SCHEDULER: (
            "every process runs every schedule, so each task fires N times per tick"
        ),
    }
)


#: What to use instead, per role.
ROLE_REMEDIES: frozendict[AuthorityRole, str] = frozendict(
    {
        AuthorityRole.RATE_LIMIT: "backend=DatabaseRateLimitBackend(db)",
        AuthorityRole.THROTTLE: "DatabaseAnonThrottle/DatabaseUserThrottle",
        AuthorityRole.CACHE: "set_cache(DatabaseCache(db)) or CACHE_BACKEND",
        AuthorityRole.QUERY_CACHE: "configure_query_cache(backend=DatabaseCache(db))",
        AuthorityRole.SESSION_STORE: "SessionAuth(store=DatabaseSessionStore())",
        AuthorityRole.LOGIN_LOCKOUT: (
            "SessionAuth(login_lockout=DatabaseLoginLockout()) and the async "
            "lockout verbs (aadmit_login_attempt)"
        ),
        AuthorityRole.OAUTH_NONCE: "OAuth2(nonce_store=DatabaseOAuthNonceStore(db))",
        AuthorityRole.OAUTH_TOKENS: "OAuth2(keep_tokens=False)",
        AuthorityRole.TASK_QUEUE: "JobQueue(db, name=...) (hyperdjango.jobs.queue)",
        AuthorityRole.TASK_SCHEDULER: "queue.schedule(Job, every_seconds=...) on a JobQueue",
    }
)


class ProcessScoped(Protocol):
    """An authority: it says where the state it decides from lives."""

    @property
    def is_process_shared(self) -> bool: ...


@dataclass(frozen=True, slots=True)
class InstalledAuthority:
    """One authority the platform put to work in this process: where its
    state lives (``process_shared``) and whether per-process state is the
    point (``per_process``: every process must run it for itself, so several
    processes are correct)."""

    role: AuthorityRole
    implementation: str
    process_shared: bool
    per_process: bool = False

    @property
    def judged_process_local(self) -> bool:
        """What the doctor refuses under several processes: state in this
        process's memory that is not per-process by declaration."""
        return not self.process_shared and not self.per_process


_installed: dict[tuple[AuthorityRole, str], InstalledAuthority] = {}
_installed_lock = threading.Lock()

_process_local_authorities = _tel_metrics.GaugeVec(
    "hyperdjango_process_local_authorities",
    "Authorities installed in this process whose state lives in this "
    "process's memory, by role. Any non-zero value with PROCESS_COUNT above "
    "one means that role decides from a per-process copy of its state.",
    label_names=("role",),
)


def _implementation_name(impl: ProcessScoped) -> str:
    cls = type(impl)
    return f"{cls.__module__}.{cls.__qualname__}"


def install_authority(
    role: AuthorityRole, impl: ProcessScoped, *, per_process: bool = False
) -> None:
    """Record that ``impl`` now decides ``role`` in this process.

    Called once where the platform puts the object to work, never per request.
    Reads ``impl.is_process_shared`` directly: an implementation that does not
    declare where its state lives cannot be installed. ``per_process`` is the
    installer's declaration that per-process state is the point (a task queue
    or scheduler built ``per_process=True``): recorded beside it, and not
    counted as process-local by the doctor.

    Raises:
        ValueError: ``role`` is one of :data:`PROCESS_SHARED_ROLES` and
            ``impl`` keeps its state in this process.
    """
    shared = bool(impl.is_process_shared)
    if not shared and role in PROCESS_SHARED_ROLES:
        raise ValueError(
            f"{_implementation_name(impl)} keeps its state in this process, but "
            f"the {role.value} role is process-shared by construction"
        )
    entry = InstalledAuthority(
        role=role,
        implementation=_implementation_name(impl),
        process_shared=shared,
        per_process=per_process,
    )
    with _installed_lock:
        _installed[(role, entry.implementation)] = entry
        local = sum(
            1 for e in _installed.values() if e.role is role and e.judged_process_local
        )
    _process_local_authorities.set_tuple((role.value,), local)


def installed_authorities() -> tuple[InstalledAuthority, ...]:
    """Every authority installed in this process, in installation order."""
    with _installed_lock:
        return tuple(_installed.values())


def process_local_authorities() -> tuple[InstalledAuthority, ...]:
    """The installed authorities whose state lives in this process's memory
    and is not per-process by declaration: what several processes break."""
    return tuple(e for e in installed_authorities() if e.judged_process_local)


def reset_installed_authorities() -> None:
    """Forget every installation — for a test that builds several apps."""
    with _installed_lock:
        _installed.clear()
    for role in AuthorityRole:
        _process_local_authorities.set_tuple((role.value,), 0)
