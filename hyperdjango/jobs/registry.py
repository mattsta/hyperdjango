"""Typed job registry for the job engine.

The ``@job`` decorator registers work under its dotted path and attaches
TYPED enqueue helpers that validate keyword arguments against the task's
signature BEFORE anything hits the database:

    from hyperdjango.jobs import Job, job

    @job
    class SendEmail(Job):
        async def task(self, to: str, subject: str = "hi") -> None: ...

    job_id = await SendEmail.enqueue(client, to="x@y.com")
    handle = await SendEmail.enqueue_handle(client, to="x@y.com", priority=5)

    SendEmail.enqueue(client, bogus=1)   # TypeError before any INSERT

Plain functions work too — they are wrapped into a generated Job subclass
(registered under ``module.funcname``; the decorator RETURNS that class, so
the worker's dotted-path import resolves to it):

    @job
    async def resize_image(url: str, width: int = 128) -> dict: ...

    await resize_image.enqueue(client, url="...")

Function jobs receive only their own kwargs — no ``self`` — so DXE
primitives (self.step / self.sleep / self.send / self.recv / self.set_event)
require a Job subclass. The original function stays reachable as ``.fn``.

Lifecycle hooks run once an outcome is recorded (``Job.on_success`` says
exactly when): a Job subclass overrides ``on_success(self, result)``,
``on_retry(self, error, attempt, delay)`` and ``on_failure(self, error)``; a
function job takes them from the decorator, without ``self``:

    @job(on_failure=alert_oncall, on_success=record_done)
    async def resize_image(url: str, width: int = 128) -> dict: ...

Enqueue-time options are explicit keyword-only parameters on the attached
``enqueue`` (queue, priority, run_at, timeout_seconds, the retry options
max_attempts, retry_strategy, retry_delay_seconds, max_retry_delay_seconds and
retry_backoff -- each, unnamed, the class's declared setting, else the
worker's -- pending_key, idempotency_key, lane, app_version,
after_commit, using,
waitfor_job, use_result_from, admin_data);
everything else in ``**task_kwargs`` is validated against the task
signature (``self`` and the worker-injected ``upstream_result`` are
ignored). An option name therefore shadows any task parameter of the same
name — pick different names for task parameters.

The helpers belong to the class they were generated for: decorate every
subclass you enqueue (an inherited ``enqueue`` is refused rather than
silently enqueueing the parent's job_name), and since the worker invokes
``task(**kwargs)``, a task with a REQUIRED positional-only parameter is
rejected at decoration time — nothing could ever supply it.

A stable name, apart from the module path. A row carries its class's
dotted path, so moving or renaming the module strands every queued row and
every schedule that names it. ``@job(name=...)`` gives the class a name of
its own, and that name is what every row and schedule carries:

    @job(name="send_email")
    class SendEmail(Job): ...

    @job(name="resize_image")
    async def resize_image(url: str) -> dict: ...

A name has no ``.`` (a dotted string is a module path, a bare one is a name)
and is one class's: a second class declaring it is refused when it registers.
A worker resolves a bare name from the registry ONLY -- it imports each of
its declared job packages (``[worker] jobs``) at start so their classes
register, and never imports anything a bare name says. The module may then
move freely; the name follows the class.

A job that PRODUCES an asset declares it as an outlet (Airflow's datasets):
``@job(outlets=["orders_export"])`` -- or ``outlets = ("orders_export",)`` on
a Job subclass -- records a materialization of each outlet asset in the
transaction that finishes every run of it (``hyperdjango.jobs.asset_runs``),
which starts an eager downstream asset and a DAG's ``on_update`` run.

A registered job is also a DAG node: inside an ``@dag`` body,
``SendEmail.node(to="ops@example.com")`` adds one (its kwargs validated the
same way, and stored as JSON in the DAG's definition; a node passed as an
argument binds that upstream's result), and ``Transform.expand(row=rows)``
adds a MAPPED node, one child job per element of an upstream's list; see
:mod:`hyperdjango.jobs.dags`.

Tooling access:

    from hyperdjango.jobs.registry import registry
    registry.resolve("myapp.jobs.SendEmail")   # -> the class
    registry.resolve("send_email")             # -> the class, by its name
    registry.name_of(SendEmail)                # -> "send_email" (else its path)
    registry.all_jobs()                        # -> {name or dotted: class}
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timedelta
from typing import Any, overload

from hyperdjango.database import Database
from hyperdjango.extensions import Registry
from hyperdjango.tenancy import InheritTenant, TenantRef

from .client import JobClient, JobHandle
from .dags import DAGNode, declare_mapped_node, declare_node
from .db import TriggerRule
from .enqueue_rules import (
    DEFAULT_IDEMPOTENT,
    WORKER_TIMEOUT,
    WorkerTimeout,
    check_asset_key,
    is_declared_job_name,
)
from .resources import refuse_resource_arguments, resource_params
from .stored_results import StoredResults, register_result_store

# Job lives in the worker runtime, and registry is on the enqueue-only import
# path (hyperdjango.jobs/__init__): an application that only enqueues does
# not pay for the worker until it decorates a job class in-process. pj
# imports this module at its top, so this is also what keeps the two apart.
lazy from .pj import Job

# Parameter names never supplied by enqueue callers: `self` is the job
# instance, `upstream_result` is injected by the worker at execution time.
_IGNORED_TASK_PARAMS = frozenset({"self", "upstream_result"})

#: A function job's lifecycle hooks (``@job(on_success=..., on_retry=...,
#: on_failure=...)``): the Job methods' arguments without ``self`` -- the
#: task's result; the error, the failed attempt's number and the retry's
#: delay; the error -- each a ``def`` or an ``async def``.
type SuccessHook = Callable[[Any], Awaitable[None] | None]
type RetryHook = Callable[[BaseException, int, timedelta], Awaitable[None] | None]
type FailureHook = Callable[[BaseException], Awaitable[None] | None]
type HookMethod = Callable[..., Awaitable[None] | None]


#: Why ``@job(on_success=...)`` is refused on a class.
_CLASS_HOOKS_REFUSED = (
    "@job(on_success=/on_retry=/on_failure=) is for function jobs; {target!r} is "
    "a class: override the Job methods on_success / on_retry / on_failure on it"
)

#: Why ``@job(max_attempts=...)`` (any class setting) is refused on a class.
_CLASS_SETTINGS_REFUSED = (
    "@job({named}) is for function jobs; {target!r} is a class: declare "
    "{those} as class attributes on it"
)


def _class_settings(
    *,
    max_attempts: int | None,
    retry_strategy: str | None,
    retry_delay_seconds: float | None,
    max_retry_delay_seconds: float | None,
    retry_backoff: float | None,
    timeout_seconds: float | None | WorkerTimeout,
    retry_on: tuple[type[BaseException], ...] | None,
    idempotent: bool,
) -> dict[str, object]:
    """The Job class settings a FUNCTION job's ``@job(...)`` names -- those
    that differ from the Job class defaults (each default means "not
    declared") -- to set on its generated class, where
    ``Job.__init_subclass__`` checks them exactly as it checks a class's own.
    Typed ``object``: entries of a class namespace for ``type()``, whose
    values are the settings' several types."""
    given: dict[str, object] = {
        "max_attempts": max_attempts,
        "retry_strategy": retry_strategy,
        "retry_delay_seconds": retry_delay_seconds,
        "max_retry_delay_seconds": max_retry_delay_seconds,
        "retry_backoff": retry_backoff,
        "retry_on": retry_on,
    }
    named = {key: value for key, value in given.items() if value is not None}
    if timeout_seconds is not WORKER_TIMEOUT:
        named["timeout_seconds"] = timeout_seconds
    if idempotent is not True:
        named["idempotent"] = idempotent
    return named


class DuplicateJobName(ValueError):
    """Two classes declared the same ``@job(name=...)``."""


def _class_origin(cls: type[Job]) -> str:
    """Where a job class was declared: ``module.qualname`` (its dotted path)."""
    return f"{cls.__module__}.{cls.__qualname__}"


class JobRegistry:
    """Every Job class this process has defined, keyed by dotted path, and
    every declared job name (``@job(name=...)``) beside them.

    A ``Job`` subclass registers itself when its class statement runs
    (``Job.__init_subclass__``), and ``@job`` registers what it decorates,
    so a worker resolves a row's ``job_name`` from here first: a class the
    process chose to load. Both maps are the platform's
    :class:`~hyperdjango.extensions.Registry` (locked, copy-on-write: a
    ``--reload`` re-registers from a worker thread while others resolve):
    the same class statement run again (a reload) replaces its class, under
    its path and its name; a name another class declared is refused
    (:class:`DuplicateJobName`).
    """

    def __init__(self) -> None:
        self._jobs: Registry[str, type[Job]] = Registry(
            subject="job",
            call="@job",
            origin=_class_origin,
            refusal=DuplicateJobName,
        )
        #: class -> the name it declared. Keyed by the exact class: a
        #: subclass of a named job is not that job, and keeps its own path.
        self._declared: Registry[type[Job], str] = Registry(
            subject="job class's declared name", call="@job"
        )

    def register(self, dotted: str, cls: type[Job]) -> None:
        self._jobs.register(dotted, cls)

    def check_name(self, name: str, cls: type[Job]) -> None:
        """Refuse ``name`` for ``cls``: ValueError for a name that is not one
        (``enqueue_rules.DECLARED_JOB_NAME``), :class:`DuplicateJobName` for a name another
        class holds. The same class statement run again (a reload) may
        re-declare its own."""
        if not is_declared_job_name(name):
            raise ValueError(
                f"@job(name={name!r}) on {cls.__module__}.{cls.__qualname__}: a "
                "job name is 1-255 letters, digits, '_', ':' or '-', starting "
                "with a letter or '_', and has no '.' (a dotted string is a "
                "module path)"
            )
        held = self._jobs.get(name)
        if held is not None and _class_origin(held) != _class_origin(cls):
            raise DuplicateJobName(
                f"job name {name!r} is already {_class_origin(held)}'s; "
                f"{_class_origin(cls)} cannot declare it too: a row naming it "
                "must mean one class"
            )

    def register_name(self, name: str, cls: type[Job]) -> None:
        """Register ``cls`` under its declared ``name`` (refused as
        :meth:`check_name` says)."""
        self.check_name(name, cls)
        self._jobs.register(name, cls)
        self._declared.register(cls, name)

    def name_of(self, cls: type[Job]) -> str:
        """The ``job_name`` a row for ``cls`` carries: its declared name,
        else its dotted path."""
        declared = self._declared.get(cls)
        if declared is not None:
            return declared
        return _class_origin(cls)

    def resolve(self, name: str) -> type[Job]:
        """The registered class for a job name -- the declared name, else the
        dotted path (KeyError if absent)."""
        return self._jobs[name]

    def get(self, name: str) -> type[Job] | None:
        """The registered class for a job name, or None."""
        return self._jobs.get(name)

    def forget_module(self, module_name: str) -> None:
        """Drop every class registered from ``module_name`` (a harness that
        generated a jobs module and removed it again), names included."""
        self._jobs.forget(
            lambda key, cls: (
                key.startswith(module_name + ".") or cls.__module__ == module_name
            )
        )
        self._declared.forget(lambda cls, _name: cls.__module__ == module_name)

    def all_jobs(self) -> dict[str, type[Job]]:
        """A copy of the full registry (dotted path or name -> class) for
        tooling."""
        return dict(self._jobs.snapshot())


#: The process-wide default registry the @job decorator populates.
registry = JobRegistry()


def _validate_task_kwargs(
    dotted: str,
    signature: inspect.Signature,
    task_kwargs: dict[str, Any],
    target: Callable[..., object],
) -> None:
    """Raise TypeError listing unknown / missing-required parameters of the
    task ``target`` (whose signature is ``signature``). Its resource
    parameters (:mod:`hyperdjango.jobs.resources`) are the worker's to
    inject: never missing, and refused by name when passed
    (``ResourceArgumentRefused``, a TypeError)."""
    refuse_resource_arguments(dotted, target, task_kwargs)
    resources = resource_params(target)
    params = [
        p
        for name, p in signature.parameters.items()
        if name not in _IGNORED_TASK_PARAMS and name not in resources
    ]
    accepts_arbitrary = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params)
    named = [
        p
        for p in params
        if p.kind
        in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    ]

    unknown = (
        [] if accepts_arbitrary else sorted(set(task_kwargs) - {p.name for p in named})
    )
    missing = sorted(
        p.name
        for p in named
        if p.default is inspect.Parameter.empty and p.name not in task_kwargs
    )
    if unknown or missing:
        problems = []
        if unknown:
            problems.append(f"unknown parameters {unknown}")
        if missing:
            problems.append(f"missing required parameters {missing}")
        raise TypeError(
            f"{dotted}: invalid task kwargs — " + "; ".join(problems)
        ) from None


def callback_job_name(what: str, callback: object, task_kwargs: dict[str, Any]) -> str:
    """The job name a run policy enqueues ``callback`` by (``@dag(on_finished=,
    on_failed=, on_sla_miss=)``): ``callback`` is a job -- an ``@job`` class
    or function job -- whose task accepts ``task_kwargs``, the arguments the
    engine hands it; refused by name, naming ``what``, when it is not or does
    not."""
    if not (isinstance(callback, type) and issubclass(callback, Job)):
        raise TypeError(
            f"{what} is a job (an @job class or function job), got {callback!r}"
        )
    name = registry.name_of(callback)
    if registry.get(name) is not callback:
        raise TypeError(
            f"{what}: {callback.__qualname__} is not a registered job; decorate it "
            "with @job so a worker resolves the name a run enqueues it by"
        )
    target = callback.typed_task()
    _validate_task_kwargs(
        f"{what} ({name})", inspect.signature(target), task_kwargs, target
    )
    return name


def _check_enqueueable_signature(dotted: str, signature: inspect.Signature) -> None:
    """Reject a task whose required arguments can never be supplied.

    The worker invokes ``task(**kwargs)``, so a required POSITIONAL-ONLY
    parameter is unsatisfiable: enqueue could only ever omit it and the job
    would crash inside a worker. Fail at decoration time instead."""
    unsatisfiable = [
        p.name
        for name, p in signature.parameters.items()
        if name not in _IGNORED_TASK_PARAMS
        and p.kind is inspect.Parameter.POSITIONAL_ONLY
        and p.default is inspect.Parameter.empty
    ]
    if unsatisfiable:
        raise TypeError(
            f"{dotted}: positional-only parameters {unsatisfiable} can never be "
            "supplied — jobs are invoked with keyword arguments only"
        )


def _reject_inherited_enqueue(caller: type[Job], owner: type[Job], dotted: str) -> None:
    """Refuse a typed enqueue reached through an undecorated subclass.

    The helpers are generated per class and closed over that class's dotted
    path and task signature, so an inherited one would enqueue the PARENT's
    job_name (running the wrong code) and validate against the parent's
    signature."""
    if caller is not owner:
        raise TypeError(
            f"{caller.__module__}.{caller.__qualname__} inherits the typed enqueue "
            f"of {dotted}; decorate it with @job so it enqueues itself"
        )


def _attach_typed_enqueue(
    cls: type[Job], dotted: str, signature: inspect.Signature
) -> None:
    """Attach validated `enqueue` / `enqueue_handle` classmethods to cls."""
    _check_enqueueable_signature(dotted, signature)

    async def enqueue(
        caller: type[Job],
        client: JobClient,
        *,
        queue: str = "default",
        priority: int = 100,
        run_at: datetime | None = None,
        run_in_seconds: float | None = None,
        tenant: TenantRef | None | InheritTenant = InheritTenant.INHERIT,
        timeout_seconds: float | None = None,
        max_attempts: int | None = None,
        retry_strategy: str | None = None,
        retry_delay_seconds: float | None = None,
        max_retry_delay_seconds: float | None = None,
        retry_backoff: float | None = None,
        pending_key: str | None = None,
        idempotency_key: str | None = None,
        lane: str | None = None,
        owner: str | None = None,
        app_version: str | None = None,
        waitfor_job: int | None = None,
        use_result_from: int | None = None,
        admin_data: dict[str, Any] | None = None,
        after_commit: bool = True,
        using: Database | None = None,
        **task_kwargs: Any,
    ) -> int:
        """Enqueue this job with kwargs validated against its task signature.

        ``app_version`` defaults to None here in the SIGNATURE, but None is
        also how ``enqueue()`` says "use the client's declared version" — so
        omitting it inherits the client's pin exactly as an untyped enqueue
        does, and passing one overrides it for this call.

        ``after_commit`` / ``using`` choose the transaction the row is part
        of, as ``JobClient.enqueue`` documents: the flow's open one by
        default, the one open on ``using``, or none (``after_commit=False``,
        written now).

        A retry option left None is not named by this enqueue: the class's
        declared setting (``max_attempts``, ``retry_strategy``, ... on the
        Job class) applies, else the worker's default.

        Raises TypeError (before any database work) when **task_kwargs has
        unknown or missing required parameters, or when reached through an
        undecorated subclass.
        """
        _reject_inherited_enqueue(caller, cls, dotted)
        _validate_task_kwargs(dotted, signature, task_kwargs, cls.typed_task())
        return await client.enqueue(
            dotted,
            queue=queue,
            priority=priority,
            run_at=run_at,
            run_in_seconds=run_in_seconds,
            tenant=tenant,
            timeout_seconds=timeout_seconds,
            max_attempts=max_attempts,
            retry_strategy=retry_strategy,
            retry_delay_seconds=retry_delay_seconds,
            max_retry_delay_seconds=max_retry_delay_seconds,
            retry_backoff=retry_backoff,
            pending_key=pending_key,
            idempotency_key=idempotency_key,
            lane=lane,
            owner=owner,
            app_version=app_version,
            waitfor_job=waitfor_job,
            use_result_from=use_result_from,
            admin_data=admin_data,
            after_commit=after_commit,
            using=using,
            **task_kwargs,
        )

    def node(
        caller: type[Job],
        *,
        node_name: str | None = None,
        trigger_rule: TriggerRule | str | None = None,
        short_circuit: bool = False,
        sla_seconds: int | None = None,
        queue: str | None = None,
        priority: int | None = None,
        capability: str | None = None,
        max_attempts: int | None = None,
        timeout_seconds: float | None = None,
        retry_strategy: str | None = None,
        retry_delay_seconds: float | None = None,
        max_retry_delay_seconds: float | None = None,
        retry_backoff: float | None = None,
        lane: str | None = None,
        **task_kwargs: Any,
    ) -> DAGNode:
        """A node of this job in the DAG whose ``@dag`` body is running.

        ``node_name`` names it in the DAG (default: the job's declared name,
        else its class or function name) -- every node of a DAG has its own.
        ``trigger_rule`` is when it may run over its upstreams' outcomes
        (default all_finished); ``short_circuit=True`` makes its task's bool
        answer decide whether anything downstream runs (False skips all of
        it); ``sla_seconds`` is when its job is expected to have finished,
        counted from the DAG's ``sla_anchor`` (a miss is recorded and handed to
        the DAG's ``on_sla_miss``). The options are enqueue options for each
        run's job (None: the run's default; ``queue`` defaults to the queue the DAG is declared
        on). ``task_kwargs`` are validated against the task's signature now;
        a node passed as one is an upstream whose result that argument
        receives, every other one must be a JSON value: the definition stores
        them. Connect nodes with ``>>``. Raises RuntimeError outside an
        ``@dag`` body."""
        _reject_inherited_enqueue(caller, cls, dotted)
        _validate_task_kwargs(dotted, signature, task_kwargs, cls.typed_task())
        return declare_node(
            dotted,
            dotted if "." not in dotted else cls.__name__,
            node_name=node_name,
            options=_node_options(
                queue,
                priority,
                capability,
                max_attempts,
                timeout_seconds,
                retry_strategy,
                retry_delay_seconds,
                max_retry_delay_seconds,
                retry_backoff,
                lane,
            ),
            task_kwargs=task_kwargs,
            target=cls.typed_task(),
            trigger_rule=trigger_rule,
            short_circuit=short_circuit,
            sla_seconds=sla_seconds,
        )

    def expand(
        caller: type[Job],
        *,
        map_over: str | None = None,
        node_name: str | None = None,
        trigger_rule: TriggerRule | str | None = None,
        sla_seconds: int | None = None,
        queue: str | None = None,
        priority: int | None = None,
        capability: str | None = None,
        max_attempts: int | None = None,
        timeout_seconds: float | None = None,
        retry_strategy: str | None = None,
        retry_delay_seconds: float | None = None,
        max_retry_delay_seconds: float | None = None,
        retry_backoff: float | None = None,
        lane: str | None = None,
        **task_kwargs: Any,
    ) -> DAGNode:
        """A MAPPED node of this job in the DAG whose ``@dag`` body is
        running: the argument ``map_over`` names is an upstream node, and
        when it finishes the run's gate writes one child job per element of
        its list result (that argument set to the element; at most
        JOB_ENGINE_MAX_MAP_LENGTH). ``map_over`` may be left out when exactly one of
        ``task_kwargs`` is an upstream node. Every other argument is the same
        for every child: a value as given, an upstream node its whole result
        (bound at claim like a plain node's; Airflow's
        ``.partial(x=upstream).expand(y=...)``). A child's ``run.upstream``
        is its mapped node's: the mapped list whole and every other bound
        upstream's result, by node name. The node finishes once every child
        has, with their results as a list in the upstream list's order --
        what a node bound to it receives. Options as :meth:`node`."""
        _reject_inherited_enqueue(caller, cls, dotted)
        _validate_task_kwargs(dotted, signature, task_kwargs, cls.typed_task())
        return declare_mapped_node(
            dotted,
            dotted if "." not in dotted else cls.__name__,
            map_over=map_over,
            node_name=node_name,
            options=_node_options(
                queue,
                priority,
                capability,
                max_attempts,
                timeout_seconds,
                retry_strategy,
                retry_delay_seconds,
                max_retry_delay_seconds,
                retry_backoff,
                lane,
            ),
            task_kwargs=task_kwargs,
            target=cls.typed_task(),
            trigger_rule=trigger_rule,
            sla_seconds=sla_seconds,
        )

    async def enqueue_handle(
        caller: type[Job], client: JobClient, **kwargs: Any
    ) -> JobHandle:
        """Like enqueue() (same options + validated task kwargs) but returns
        a JobHandle for waiting/cancelling/event access."""
        job_id: int = await caller.enqueue(client, **kwargs)  # type: ignore[attr-defined]
        return JobHandle(id=job_id, client=client)

    # Deliberate metaprogramming: the decorator generates per-class enqueue
    # helpers closed over this class's dotted path and task signature, so
    # they must be installed on the class object itself. They are
    # classmethods so a call through an undecorated subclass is visible (and
    # refused) instead of silently enqueueing the parent. (Job declares
    # job_name as a ClassVar; the enqueue helpers are dynamic by
    # nature, hence the attr-defined waivers.)
    cls.enqueue = classmethod(enqueue)  # type: ignore[attr-defined]
    cls.enqueue_handle = classmethod(enqueue_handle)  # type: ignore[attr-defined]
    cls.node = classmethod(node)  # type: ignore[attr-defined]
    cls.expand = classmethod(expand)  # type: ignore[attr-defined]
    cls.job_name = dotted


def _node_options(
    queue: str | None,
    priority: int | None,
    capability: str | None,
    max_attempts: int | None,
    timeout_seconds: float | None,
    retry_strategy: str | None,
    retry_delay_seconds: float | None,
    max_retry_delay_seconds: float | None,
    retry_backoff: float | None,
    lane: str | None,
) -> dict[str, str | int | float]:
    """The enqueue options a DAG node names (None: not named -- its DAG's
    node_defaults, else the run's default; a retry option then the job
    class's, else the worker's)."""
    return {
        key: value
        for key, value in (
            ("queue", queue),
            ("priority", priority),
            ("capability", capability),
            ("max_attempts", max_attempts),
            ("timeout_seconds", timeout_seconds),
            ("retry_strategy", retry_strategy),
            ("retry_delay_seconds", retry_delay_seconds),
            ("max_retry_delay_seconds", max_retry_delay_seconds),
            ("retry_backoff", retry_backoff),
            ("lane", lane),
        )
        if value is not None
    }


def _register_job_class[J: Job](cls: type[J], name: str | None = None) -> type[J]:
    dotted = f"{cls.__module__}.{cls.__name__}"
    if name is not None:
        registry.check_name(name, cls)
    # every refusal (the name, the signature) before anything is registered
    _attach_typed_enqueue(cls, name or dotted, inspect.signature(cls.typed_task()))
    registry.register(dotted, cls)
    if name is not None:
        registry.register_name(name, cls)
    return cls


def _success_method(hook: SuccessHook) -> HookMethod:
    if inspect.iscoroutinefunction(hook):

        async def on_success(self: Job, result: Any) -> None:
            returned = hook(result)
            if returned is not None:
                await returned

        return on_success

    def on_success_sync(self: Job, result: Any) -> Awaitable[None] | None:
        return hook(result)

    return on_success_sync


def _retry_method(hook: RetryHook) -> HookMethod:
    if inspect.iscoroutinefunction(hook):

        async def on_retry(
            self: Job, error: BaseException, attempt: int, delay: timedelta
        ) -> None:
            returned = hook(error, attempt, delay)
            if returned is not None:
                await returned

        return on_retry

    def on_retry_sync(
        self: Job, error: BaseException, attempt: int, delay: timedelta
    ) -> Awaitable[None] | None:
        return hook(error, attempt, delay)

    return on_retry_sync


def _failure_method(hook: FailureHook) -> HookMethod:
    if inspect.iscoroutinefunction(hook):

        async def on_failure(self: Job, error: BaseException) -> None:
            returned = hook(error)
            if returned is not None:
                await returned

        return on_failure

    def on_failure_sync(self: Job, error: BaseException) -> Awaitable[None] | None:
        return hook(error)

    return on_failure_sync


def _hook_methods(
    on_success: SuccessHook | None,
    on_retry: RetryHook | None,
    on_failure: FailureHook | None,
) -> dict[str, HookMethod]:
    """The generated Job class's lifecycle methods for a function job's
    ``@job(on_success=..., on_retry=..., on_failure=...)``: each calls the
    given function WITHOUT self, and is ``async def`` exactly when the
    function is -- the worker runs an async hook on its loop and a
    synchronous one on a job thread (Job.on_success says when each fires)."""
    for name, hook in (
        ("on_success", on_success),
        ("on_retry", on_retry),
        ("on_failure", on_failure),
    ):
        if hook is not None and not callable(hook):
            raise TypeError(f"@job({name}=...) must be callable, got {hook!r}")
    methods: dict[str, HookMethod] = {}
    if on_success is not None:
        methods["on_success"] = _success_method(on_success)
    if on_retry is not None:
        methods["on_retry"] = _retry_method(on_retry)
    if on_failure is not None:
        methods["on_failure"] = _failure_method(on_failure)
    return methods


def _register_function(
    fn: Callable[..., Any],
    hooks: dict[str, HookMethod] | None = None,
    name: str | None = None,
    settings: dict[str, object] | None = None,
) -> type[Job]:
    """Wrap a plain (async or sync) function into a registered Job subclass.

    The generated class replaces the function at its module-level name (the
    decorator returns it), so the worker's dotted-path lookup resolves to a
    Job subclass. The task receives ONLY the enqueued kwargs — no self —
    so DXE primitives need a real Job subclass instead. ``hooks`` are its
    lifecycle methods (:func:`_hook_methods`); ``settings`` its class
    settings (:func:`_class_settings`), checked as the class is created.
    """
    if inspect.iscoroutinefunction(fn):

        async def task(self: Job, **kwargs: Any) -> Any:
            return await fn(**kwargs)

    else:

        def task(self: Job, **kwargs: Any) -> Any:  # type: ignore[misc]
            return fn(**kwargs)

    cls = type(
        fn.__name__,
        (Job,),
        {
            "task": task,
            "fn": staticmethod(fn),
            "__module__": fn.__module__,
            "__qualname__": fn.__qualname__,
            "__doc__": fn.__doc__,
            **(hooks or {}),
            **(settings or {}),
        },
    )
    dotted = f"{fn.__module__}.{fn.__name__}"
    if name is not None:
        registry.check_name(name, cls)
    _attach_typed_enqueue(cls, name or dotted, inspect.signature(fn))
    registry.register(dotted, cls)
    if name is not None:
        registry.register_name(name, cls)
    return cls


@overload
def job[J: Job](target: type[J]) -> type[J]: ...


@overload
def job(target: Callable[..., Any]) -> type[Job]: ...


@overload
def job(
    target: None = None,
    *,
    name: str | None = None,
    on_success: SuccessHook | None = None,
    on_retry: RetryHook | None = None,
    on_failure: FailureHook | None = None,
    outlets: Sequence[str] = (),
    result_store: StoredResults | None = None,
    max_attempts: int | None = None,
    retry_strategy: str | None = None,
    retry_delay_seconds: float | None = None,
    max_retry_delay_seconds: float | None = None,
    retry_backoff: float | None = None,
    timeout_seconds: float | None | WorkerTimeout = WORKER_TIMEOUT,
    retry_on: tuple[type[BaseException], ...] | None = None,
    idempotent: bool = DEFAULT_IDEMPOTENT,
) -> Callable[[Callable[..., Any]], type[Job]]: ...


def job[J: Job](
    target: type[J] | Callable[..., Any] | None = None,
    *,
    name: str | None = None,
    on_success: SuccessHook | None = None,
    on_retry: RetryHook | None = None,
    on_failure: FailureHook | None = None,
    outlets: Sequence[str] = (),
    result_store: StoredResults | None = None,
    max_attempts: int | None = None,
    retry_strategy: str | None = None,
    retry_delay_seconds: float | None = None,
    max_retry_delay_seconds: float | None = None,
    retry_backoff: float | None = None,
    timeout_seconds: float | None | WorkerTimeout = WORKER_TIMEOUT,
    retry_on: tuple[type[BaseException], ...] | None = None,
    idempotent: bool = DEFAULT_IDEMPOTENT,
) -> type[J] | type[Job] | Callable[[Callable[..., Any]], type[Job]]:
    """Register a Job subclass or a plain function as a typed, enqueueable
    job (see module docstring for the full contract).

    ``@job(name="send_email")`` gives the job a stable name, apart from its
    module path: rows and schedules carry the name, so the module can move
    without stranding them (see the module docstring).

    ``@job(on_success=..., on_retry=..., on_failure=...)`` gives a FUNCTION
    job its lifecycle hooks -- ``on_success(result)``, ``on_retry(error,
    attempt, delay)``, ``on_failure(error)``, each ``def`` or ``async def``
    (Job.on_success says when each fires). A Job subclass overrides those
    methods instead; passing hooks for one is refused, so a class never has
    two sources of the same hook.

    ``@job(outlets=["key", ...])`` names the assets the job produces: each
    finished run records a materialization of every one (see the module
    docstring); each key is checked now, and must be a declared asset when
    the job runs.

    ``@job(result_store=StoredResults(storage))`` keeps the job's result in
    that storage, with only a pointer in ``jorb.result``; every reader gets
    the result back transparently (:mod:`hyperdjango.jobs.stored_results`).

    ``@job(max_attempts=..., retry_strategy=..., retry_delay_seconds=...,
    max_retry_delay_seconds=..., retry_backoff=..., timeout_seconds=...,
    retry_on=(...), idempotent=False)`` give a FUNCTION job the class
    settings a Job subclass declares as attributes: set on its generated
    class and checked there exactly as a class's own (``Job.__init_subclass__``:
    a retry setting that is no policy, a timeout of 0, a ``retry_on`` that is
    no tuple of exception classes are refused by name). Left out, each is
    the Job default (no retry policy of its own, the worker's timeout, every
    failure retried, idempotent). A class declares them itself; naming them
    here for one is refused, as hooks are."""
    hooks = _hook_methods(on_success, on_retry, on_failure)
    settings = _class_settings(
        max_attempts=max_attempts,
        retry_strategy=retry_strategy,
        retry_delay_seconds=retry_delay_seconds,
        max_retry_delay_seconds=max_retry_delay_seconds,
        retry_backoff=retry_backoff,
        timeout_seconds=timeout_seconds,
        retry_on=retry_on,
        idempotent=idempotent,
    )
    produced = tuple(dict.fromkeys(check_asset_key(key) for key in outlets))
    if result_store is not None:
        register_result_store(result_store)
    if target is None:
        # ``@job(...)``: the decorator that applies these hooks to its target.
        def decorate(fn: Callable[..., Any]) -> type[Job]:
            return job(
                fn,
                name=name,
                on_success=on_success,
                on_retry=on_retry,
                on_failure=on_failure,
                outlets=outlets,
                result_store=result_store,
                max_attempts=max_attempts,
                retry_strategy=retry_strategy,
                retry_delay_seconds=retry_delay_seconds,
                max_retry_delay_seconds=max_retry_delay_seconds,
                retry_backoff=retry_backoff,
                timeout_seconds=timeout_seconds,
                retry_on=retry_on,
                idempotent=idempotent,
            )

        return decorate
    if isinstance(target, type):
        if not issubclass(target, Job):
            raise TypeError(
                f"@job on a class requires a hyperdjango.jobs.Job subclass, "
                f"got {target!r}"
            )
        if hooks:
            raise TypeError(_CLASS_HOOKS_REFUSED.format(target=target))
        if settings:
            raise TypeError(
                _CLASS_SETTINGS_REFUSED.format(
                    named=", ".join(f"{key}=" for key in settings),
                    target=target,
                    those=", ".join(settings),
                )
            )
        registered = _register_job_class(target, name)
        if produced:
            registered.outlets = produced
        if result_store is not None:
            registered.result_store = result_store
        return registered
    if callable(target):
        function_job = _register_function(target, hooks, name, settings)
        if produced:
            function_job.outlets = produced
        if result_store is not None:
            function_job.result_store = result_store
        return function_job
    raise TypeError(f"@job target must be a Job subclass or callable, got {target!r}")
