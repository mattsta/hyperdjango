"""Assets: declared data products, the asset graph, and what reads them.

An ASSET is a named data product -- a table, a file, a model -- with its
dependencies on other assets (its lineage), produced by a job:

    from datetime import date
    from hyperdjango.jobs import (
        Automation, DailyPartitions, Freshness, MaterializeResult, asset,
        asset_check, CheckResult,
    )

    @asset(key="raw_orders", partitions=DailyPartitions(start=date(2026, 1, 1)))
    async def raw_orders(ctx) -> MaterializeResult:
        rows = await load_day(ctx.partition_window)
        return MaterializeResult(metadata={"rows": rows}, data_version=str(rows))

    @asset(
        key="orders_daily",
        deps=["raw_orders"],
        partitions=DailyPartitions(start=date(2026, 1, 1)),
        code_version="2",
        freshness=Freshness(max_lag_seconds=26 * 3600),
        automation=Automation.eager(),
    )
    async def orders_daily(ctx) -> MaterializeResult: ...

    @asset_check(asset="orders_daily", blocking=True)
    async def no_null_ids(ctx) -> CheckResult:
        return CheckResult(passed=await count_nulls(ctx.asset_partition) == 0)

    queue.asset(raw_orders)
    queue.asset(orders_daily)       # synced to jorb_asset when the queue starts

``@asset`` on a function (``fn(ctx, ...)``, ``ctx`` an :class:`AssetContext`)
or on a ``Job`` subclass (its ``task(self, ...)`` reads ``self.asset``)
registers the asset's MATERIALIZER: a job named ``asset:<key>``, so durable
execution, retries, timeouts, queues and limits apply unchanged. It answers a
:class:`MaterializeResult` (or None); its success records a MATERIALIZATION
(``jorb_asset_event``) in the transaction that finishes the job -- exactly
once -- with the upstream versions it read.

VALUES pass between assets (Dagster's IO managers, on the engine's own
primitives): ``MaterializeResult(value=...)`` is the asset's value, kept as
its job's result and on its materialization -- inline JSON, or through the
asset's ``@asset(result_store=StoredResults(...))`` (the store, pointer,
SHA-256 check and retention sweep jobs and DAG nodes use). A downstream
receives it by naming the parameter: ``@asset(ins={"orders": "raw_orders"})``
hands ``orders`` the value of ``raw_orders``'s LATEST materialization for the
partition it reads (through the dependency's partition mapping), read back
from its store and typed by the parameter's annotation at claim, with the
materialization it came from recorded as that input's lineage. An upstream
with no materialization carrying a value refuses the materializer by name
before it runs.

The materializer's other parameters are RESOURCES, by annotation, exactly as
for a job's task (:mod:`hyperdjango.jobs.resources`): ``def orders_daily(ctx,
orders: list[dict[str, int]], api: Api)`` gets ``api`` from the queue's
providers at claim, refused by name when none provides it. ``external_asset`` declares an
asset produced elsewhere: an external system reports OBSERVATIONS of it
through the admin API, and any job may declare it as an ``outlet``
(``@job(outlets=["key"])``, Airflow's datasets), recording a materialization
of it when it finishes. ``@asset_check`` declares a data-quality check that
runs after every materialization of its asset; a BLOCKING one that fails holds
the asset's downstream.

The asset graph is synced -- ``queue.asset(...)`` writes ``jorb_asset``,
``jorb_asset_dependency`` and ``jorb_asset_check`` when the queue starts
(:func:`hyperdjango.jobs.asset_store.sync_assets`) -- so any process reads it
without the application's code. Materializing a selection builds a DAG run
from the graph (:mod:`hyperdjango.jobs.asset_runs`); automation, backfills,
staleness and freshness are :mod:`hyperdjango.jobs.automation`,
:mod:`hyperdjango.jobs.asset_runs` and :mod:`hyperdjango.jobs.asset_store`.
services/pyjobby/docs/ASSETS.md is the guide.
"""

from __future__ import annotations

import inspect
from annotationlib import Format, get_annotations
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Final, overload

from hyperdjango.civil import zone_info
from hyperdjango.extensions import Registry
from hyperdjango.immortal import immortal
from hyperdjango.types import JSONValue

from .asset_partitions import (
    PartitionMapping,
    PartitionsDefinition,
    TimeWindow,
)
from .cron import validate_cron
from .dags import AssetValueRef, RunContext, check_json, check_run_limit
from .db import AutomationCondition, CheckSeverity
from .enqueue_rules import ASSET_KEY, check_asset_key
from .registry import registry as job_registry
from .resources import Resource, resource_params
from .stored_results import ResultRefused, StoredResults, register_result_store

# The materializer and check jobs are Job subclasses: declaring an asset is
# what loads the worker runtime, as declaring an @job class does.
lazy from .pj import Job

#: An asset check's name, unique per asset: the same shape.
CHECK_NAME: Final = ASSET_KEY

#: The prefix of a materializer job's name.
MATERIALIZER_PREFIX: Final = "asset:"
#: The prefix of an asset check job's name.
CHECK_PREFIX: Final = "asset_check:"


class DuplicateAssetKey(ValueError):
    """Two declarations claimed one asset key (or one check name of an asset)."""


def materializer_job_name(key: str) -> str:
    """The job that materializes asset ``key``."""
    return f"{MATERIALIZER_PREFIX}{key}"


def check_job_name(asset_key: str, name: str) -> str:
    """The job that runs check ``name`` of asset ``asset_key``."""
    return f"{CHECK_PREFIX}{asset_key}:{name}"


# =============================================================================
# Policies: freshness, automation, dependencies
# =============================================================================


@dataclass(frozen=True, slots=True)
class Freshness:
    """An asset's freshness policy: it is expected to have been materialized
    within ``max_lag_seconds`` (of its last materialization, of any
    partition). Past it a freshness miss is recorded once, counted
    (``hyperdjango_jobs_asset_freshness_missed_total``) and reported by the
    doctor (``jobs/asset_freshness``)."""

    max_lag_seconds: int

    def __post_init__(self) -> None:
        if (
            check_run_limit("Freshness(max_lag_seconds=...)", self.max_lag_seconds)
            is None
        ):
            raise ValueError("Freshness(max_lag_seconds=...) is a whole number above 0")


@dataclass(frozen=True, slots=True)
class Automation:
    """When automation materializes an asset, evaluated by every scheduler
    pass (:mod:`hyperdjango.jobs.automation`); build one with
    :meth:`eager`, :meth:`on_cron` or :meth:`missing`."""

    condition: AutomationCondition
    cron: str | None = None
    timezone: str = "UTC"
    all_upstreams_updated: bool = False

    @classmethod
    def eager(cls) -> Automation:
        """Materialize a partition once an upstream partition it reads was
        materialized after it (and its blocking checks passed)."""
        return cls(AutomationCondition.EAGER)

    @classmethod
    def on_cron(
        cls, cron: str, *, timezone: str = "UTC", all_upstreams_updated: bool = False
    ) -> Automation:
        """Materialize on each tick of ``cron`` in ``timezone`` (the latest
        partition of a time-window asset) -- with ``all_upstreams_updated``,
        only once every upstream has a materialization newer than its own."""
        validate_cron(cron)
        zone_info(timezone)
        return cls(AutomationCondition.ON_CRON, cron, timezone, all_upstreams_updated)

    @classmethod
    def missing(cls) -> Automation:
        """Materialize partitions that have never been materialized (newest
        first, a bounded number per pass)."""
        return cls(AutomationCondition.MISSING)

    @classmethod
    def stale(cls) -> Automation:
        """Materialize partitions whose latest materialization is stale: the
        asset's code version changed since, or an upstream it read has a
        newer event with another data version (once per stale
        materialization)."""
        return cls(AutomationCondition.STALE)


@dataclass(frozen=True, slots=True)
class AssetDep:
    """A dependency on asset ``key``, through ``mapping`` (None: the default
    for the two sides' partitions -- :func:`~hyperdjango.jobs.asset_partitions.default_mapping`)."""

    key: str
    mapping: PartitionMapping | None = None

    def __post_init__(self) -> None:
        check_asset_key(self.key)


#: What ``deps=`` takes: keys, declared assets, or AssetDeps.
type DepSpec = str | DeclaredAsset | AssetDep


def _dep(spec: DepSpec) -> AssetDep:
    if isinstance(spec, AssetDep):
        return spec
    if isinstance(spec, DeclaredAsset):
        return AssetDep(spec.key)
    if isinstance(spec, str):
        return AssetDep(check_asset_key(spec))
    raise TypeError(
        f"a dependency is an asset key, an @asset or an AssetDep, got {spec!r}"
    )


# =============================================================================
# What a materializer and a check answer
# =============================================================================


def _check_answer(what: str, value: JSONValue) -> None:
    """``check_json`` for a part of a job's answer: its refusal is the
    answer's (:class:`~hyperdjango.jobs.stored_results.ResultRefused`),
    which the worker dead-letters once rather than retrying."""
    try:
        check_json(what, value)
    except ValueError as refused:
        raise ResultRefused(str(refused)) from refused


@dataclass(frozen=True, slots=True)
class MaterializeResult:
    """What a materializer answers: ``metadata`` (a JSON object, shown with
    the materialization as it is), ``data_version`` (the produced data's
    version: a downstream that read an unchanged version is not stale) and
    ``value`` -- the asset's VALUE, what a downstream declaring it in
    ``ins=`` receives: any JSON value, kept as the materializer job's result
    and on the materialization (through the asset's ``result_store`` when it
    declares one). None: the materialization carries no value. A value (or
    metadata) with no JSON form (NaN, a datetime, bytes, a set, a non-str
    key) is refused here, by name -- the check a job's result is held to --
    as :class:`~hyperdjango.jobs.stored_results.ResultRefused`, so the work
    that built it fails where it builds it, and its job is dead-lettered
    once, never re-run (a re-run would build it again)."""

    metadata: Mapping[str, JSONValue] = field(default_factory=dict)
    data_version: str | None = None
    value: JSONValue = None

    def __post_init__(self) -> None:
        if not isinstance(self.metadata, Mapping) or not all(
            isinstance(k, str) for k in self.metadata
        ):
            raise ValueError("MaterializeResult(metadata=...) is a JSON object")
        _check_answer("MaterializeResult(metadata=...)", dict(self.metadata))
        if self.value is not None:
            _check_answer("MaterializeResult(value=...)", self.value)
        if self.data_version is not None and not isinstance(self.data_version, str):
            raise ValueError("MaterializeResult(data_version=...) is a str or None")


@dataclass(frozen=True, slots=True)
class CheckResult:
    """What an asset check answers: whether it ``passed``, how bad a failure
    is (``severity``), a ``description`` and ``metadata`` shown with it."""

    passed: bool
    severity: CheckSeverity = CheckSeverity.ERROR
    description: str | None = None
    metadata: Mapping[str, JSONValue] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.passed, bool):
            raise ValueError(f"CheckResult(passed=...) is a bool, got {self.passed!r}")
        CheckSeverity(self.severity)
        _check_answer("CheckResult(metadata=...)", dict(self.metadata))


# =============================================================================
# What a materializer and a check read
# =============================================================================


@dataclass(frozen=True, slots=True)
class AssetInput:
    """One upstream version a materialization reads: the upstream asset, the
    partition read (None: unpartitioned, or ``all_partitions``), its latest
    event then (None: none yet) and that event's data version -- and, when
    the materializer receives the upstream's VALUE (``ins=``), the
    materialization that value came from (its lineage)."""

    upstream_key: str
    upstream_partition: str | None
    all_partitions: bool
    event_id: int | None
    data_version: str | None
    value_event_id: int | None = None


@dataclass(frozen=True, slots=True)
class AssetContext:
    """What a materializer knows: the asset, the partition it materializes
    and that partition's time window (None unless time-partitioned), its
    declared code version, the run it is a node of, and the upstream
    partitions it reads with their latest versions (``inputs``, recorded with
    the materialization -- what staleness compares)."""

    asset_key: str
    asset_partition: str | None
    partition_window: TimeWindow | None
    code_version: str | None
    run: RunContext | None
    upstream_partitions: Mapping[str, tuple[str, ...]]
    inputs: tuple[AssetInput, ...]


@dataclass(frozen=True, slots=True)
class CheckedMaterialization:
    """The materialization a check judges."""

    event_id: int
    data_version: str | None
    metadata: Mapping[str, JSONValue]


@dataclass(frozen=True, slots=True)
class CheckContext:
    """What an asset check knows: the asset and partition it checks, the
    materialization it judges, the run it is a node of."""

    asset_key: str
    asset_partition: str | None
    partition_window: TimeWindow | None
    check_name: str
    materialization: CheckedMaterialization
    run: RunContext | None


#: The asset context of the materializer or check running in this flow.
_CURRENT_ASSET: ContextVar[AssetContext | CheckContext | None] = ContextVar(
    "hyperdjango_jobs_asset", default=None
)


def current_asset() -> AssetContext | CheckContext | None:
    """The context of the materializer (or check) running in this flow;
    None outside one. :func:`require_asset` / :func:`require_check` answer
    the one a job knows it has, typed, or refuse by name."""
    return _CURRENT_ASSET.get()


class NoAssetContext(LookupError):
    """A job asked for a materializer's or an asset check's context
    (``Job.require_asset()`` / ``require_check()``, or the functions of those
    names) and is not that: it runs as no node of a materialization run, or
    as the other kind."""


def materializer_context(
    who: str, context: AssetContext | CheckContext | None
) -> AssetContext:
    """``context`` when it is a materializer's, else :class:`NoAssetContext`
    naming ``who`` asked and what the job is instead."""
    if isinstance(context, AssetContext):
        return context
    raise NoAssetContext(
        f"{who}: a materializer's context is bound by the materialization run "
        "it is a node of (hyperdjango.jobs.asset_runs), and this job "
        + (
            "is in none"
            if context is None
            else "is an asset check: it reads a CheckContext (require_check())"
        )
    )


def check_context(
    who: str, context: AssetContext | CheckContext | None
) -> CheckContext:
    """``context`` when it is an asset check's, else :class:`NoAssetContext`
    naming ``who`` asked and what the job is instead."""
    if isinstance(context, CheckContext):
        return context
    raise NoAssetContext(
        f"{who}: an asset check's context is bound by the materialization run "
        "it is a node of (hyperdjango.jobs.asset_runs), and this job "
        + (
            "is in none"
            if context is None
            else "is a materializer: it reads an AssetContext (require_asset())"
        )
    )


def require_asset() -> AssetContext:
    """The context of the materializer running in this flow, or
    :class:`NoAssetContext` by name: the typed :func:`current_asset`."""
    return materializer_context("require_asset()", _CURRENT_ASSET.get())


def require_check() -> CheckContext:
    """The context of the asset check running in this flow, or
    :class:`NoAssetContext` by name: the typed :func:`current_asset`."""
    return check_context("require_check()", _CURRENT_ASSET.get())


def bind_asset_context(context: AssetContext | CheckContext | None) -> None:
    """Make ``context`` the flow's asset context (the worker, inside the
    job's own context, before the task runs)."""
    _CURRENT_ASSET.set(context)


# =============================================================================
# Declarations and the registry
# =============================================================================


@dataclass(frozen=True, slots=True)
class DeclaredAsset:
    """An asset as declared: what ``queue.asset(...)`` writes to
    ``jorb_asset`` and what materialize / backfill / lineage take."""

    key: str
    deps: tuple[AssetDep, ...]
    group: str | None
    description: str | None
    partitions: PartitionsDefinition | None
    code_version: str | None
    freshness: Freshness | None
    automation: Automation | None
    #: Its materializer job (``asset:<key>``); None for an external asset.
    job_name: str | None
    #: ``module.qualname`` of the declaration: who holds the key.
    origin: str
    #: The upstream VALUES its materializer takes (``@asset(ins=...)``):
    #: parameter -> upstream asset key, each one of ``deps``.
    ins: frozendict[str, str] = field(default_factory=frozendict)


@dataclass(frozen=True, slots=True)
class DeclaredCheck:
    """An asset check as declared (``jorb_asset_check``)."""

    asset_key: str
    name: str
    blocking: bool
    job_name: str
    description: str | None
    origin: str


def _asset_origin(declared: DeclaredAsset) -> str:
    return declared.origin


def _check_origin(declared: DeclaredCheck) -> str:
    return declared.origin


class AssetRegistry:
    """Every asset and check this process declared, each map the platform's
    :class:`~hyperdjango.extensions.Registry` (locked, copy-on-write). A key
    (or a check name of an asset) another declaration holds is refused
    (:class:`DuplicateAssetKey`); the same declaration made again (a reload)
    replaces it."""

    def __init__(self) -> None:
        self._assets: Registry[str, DeclaredAsset] = Registry(
            subject="asset key",
            call="@asset",
            origin=_asset_origin,
            refusal=DuplicateAssetKey,
        )
        self._checks: Registry[tuple[str, str], DeclaredCheck] = Registry(
            subject="asset check",
            call="@asset_check",
            origin=_check_origin,
            refusal=DuplicateAssetKey,
        )

    def register(self, declared: DeclaredAsset) -> None:
        self._assets.register(declared.key, declared)

    def register_check(self, declared: DeclaredCheck) -> None:
        self._checks.register((declared.asset_key, declared.name), declared)

    def get(self, key: str) -> DeclaredAsset | None:
        return self._assets.get(key)

    def all_assets(self) -> dict[str, DeclaredAsset]:
        return dict(self._assets.snapshot())

    def checks_of(self, key: str) -> tuple[DeclaredCheck, ...]:
        """The checks declared on asset ``key``, by name."""
        return tuple(
            check
            for (asset, _), check in sorted(self._checks.snapshot().items())
            if asset == key
        )

    def forget_module(self, module_name: str) -> None:
        """Drop every asset and check declared from ``module_name``."""
        self._assets.forget_origin(module_name)
        self._checks.forget_origin(module_name)


#: The process-wide registry ``@asset`` / ``@asset_check`` populate.
asset_registry = AssetRegistry()


#: A materializer function: ``fn(ctx, ...)`` -- its context, then the
#: upstream values it declares (``ins=``) and its resources -- async or not.
type MaterializerFn = Callable[
    ..., Awaitable[MaterializeResult | None] | MaterializeResult | None
]
#: A check function: ``fn(ctx, ...)`` -- its context, then its resources --
#: async or not.
type CheckFn = Callable[..., Awaitable[CheckResult] | CheckResult]

#: What a function asset's or check's task passes on after the context: its
#: upstream values (typed by their annotations) and its resources (any class
#: the application provides).
type TaskArgument = JSONValue | Resource


def _after_context(fn: Callable[..., object]) -> Callable[..., object]:
    """The task parameters of a function asset or check ``fn(ctx, ...)``:
    a callable carrying ``fn``'s signature and annotations WITHOUT its first
    (context) parameter -- what ``Job.typed_task()`` answers for the
    generated class, so resources (:func:`~hyperdjango.jobs.resources.resource_params`)
    and value bindings are read off the rest exactly as for a job's task.
    A function with no positional first parameter is refused by name."""
    signature = inspect.signature(fn)
    parameters = list(signature.parameters.values())
    if not parameters or parameters[0].kind not in (
        inspect.Parameter.POSITIONAL_ONLY,
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
    ):
        raise TypeError(
            f"{fn.__module__}.{fn.__qualname__}: an asset or check function takes "
            "its context as its first, positional parameter (fn(ctx, ...))"
        )
    context = parameters[0].name
    annotations = {
        name: annotation
        for name, annotation in get_annotations(fn, format=Format.FORWARDREF).items()
        if name != context
    }

    def task_parameters(**arguments: TaskArgument) -> None:
        """Never called: its signature and annotations are the view."""
        raise NotImplementedError(f"{fn.__qualname__}: a signature view, not a task")

    # A function's signature and annotations are what inspect.signature and
    # annotationlib read off it: this view carries fn's without the context,
    # so the platform's readers (resources, value typing) take it as they
    # take any task. Its module resolves fn's string annotations.
    task_parameters.__signature__ = signature.replace(parameters=parameters[1:])  # type: ignore[attr-defined]
    # annotations-walk: a task function's signature view, not a model
    task_parameters.__annotations__ = annotations
    task_parameters.__module__ = fn.__module__
    task_parameters.__qualname__ = immortal(fn.__qualname__)
    return task_parameters


def _function_job(
    name: str,
    fn: Callable[..., object],
    reads_context: Callable[[Job], AssetContext | CheckContext],
    parameters: Callable[..., object],
) -> type[Job]:
    """A Job subclass whose task calls ``fn`` with this job's context (what
    ``reads_context`` reads off it) and the arguments the worker injected --
    its upstream values and its resources -- on the loop for an ``async
    def``, on a job thread otherwise -- registered under ``name``. Its
    ``typed_task()`` is ``fn``'s signature after the context
    (``parameters``, :func:`_after_context`)."""
    if inspect.iscoroutinefunction(fn):

        async def task(self: Job, **arguments: TaskArgument) -> object:
            return await fn(reads_context(self), **arguments)

    else:

        def task(self: Job, **arguments: TaskArgument) -> object:  # type: ignore[misc]
            return fn(reads_context(self), **arguments)

    def typed_task(cls: type[Job]) -> Callable[..., object]:
        return parameters

    cls = type(
        fn.__name__,
        (Job,),
        {
            "task": task,
            "typed_task": classmethod(typed_task),
            "__module__": fn.__module__,
            "__qualname__": fn.__qualname__,
            "__doc__": fn.__doc__,
        },
    )
    _register_job(name, cls)
    return cls


#: What ``ins=`` maps a parameter to: an upstream asset's key, or the
#: declared asset.
type InSpec = str | DeclaredAsset


def _check_ins(
    key: str, target: Callable[..., object], ins: Mapping[str, InSpec]
) -> frozendict[str, str]:
    """``ins`` (parameter -> upstream) as asset ``key``'s materializer can
    take it, refused by name otherwise: each parameter one of the task's
    (``target``: its typed task), never a resource parameter (a value is a
    JSON value, typed by its annotation); and every other parameter without
    a default is a resource -- a materializer is called with its values and
    its resources, nothing else."""
    signature = inspect.signature(target)
    named = {
        name: parameter
        for name, parameter in signature.parameters.items()
        if name != "self"
        and parameter.kind
        not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
    }
    takes_any = any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in signature.parameters.values()
    )
    resources = resource_params(target)
    checked: dict[str, str] = {}
    for param, upstream in ins.items():
        if isinstance(upstream, DeclaredAsset):
            upstream_key = upstream.key
        elif isinstance(upstream, str):
            upstream_key = check_asset_key(upstream)
        else:
            raise TypeError(
                f"@asset({key!r}) ins={{{param!r}: ...}} names an upstream asset by "
                f"its key or its @asset, got {upstream!r}"
            )
        if param not in named and not takes_any:
            raise TypeError(
                f"@asset({key!r}) ins={{{param!r}: {upstream_key!r}}}: its "
                f"materializer takes no parameter {param!r} (it takes "
                f"{sorted(named)})"
            )
        if param in resources:
            raise TypeError(
                f"@asset({key!r}) ins={{{param!r}: {upstream_key!r}}}: {param!r} is "
                f"annotated {resources[param].__qualname__}, a resource type; an "
                "upstream value is a JSON value -- annotate it with the value's type"
            )
        checked[param] = upstream_key
    unfed = sorted(
        name
        for name, parameter in named.items()
        if name not in checked
        and name not in resources
        and parameter.default is inspect.Parameter.empty
    )
    if unfed:
        raise TypeError(
            f"@asset({key!r}): parameters {unfed} are neither upstream values "
            "(ins={...}) nor resources (annotated with a provided type), and a "
            "materializer is handed nothing else"
        )
    return frozendict(checked)


def _register_job(name: str, cls: type[Job]) -> None:
    """Register ``cls`` under the job name ``name`` (and its dotted path)."""
    job_registry.check_name(name, cls)
    cls.job_name = name
    job_registry.register(f"{cls.__module__}.{cls.__qualname__}", cls)
    job_registry.register_name(name, cls)


def _declared(
    key: str,
    *,
    deps: Sequence[DepSpec],
    group: str | None,
    description: str | None,
    partitions: PartitionsDefinition | None,
    code_version: str | None,
    freshness: Freshness | None,
    automation: Automation | None,
    job_name: str | None,
    origin: str,
    ins: frozendict[str, str] = frozendict(),
) -> DeclaredAsset:
    check_asset_key(key)
    dependencies = tuple(_dep(spec) for spec in deps)
    # An upstream whose value the materializer takes is a dependency: one
    # ins= names is added with its default mapping when deps= does not name
    # it (as a DAG node passed as an argument makes the edge).
    named = {dep.key for dep in dependencies}
    dependencies += tuple(
        AssetDep(upstream)
        for upstream in dict.fromkeys(ins.values())
        if upstream not in named
    )
    names = [d.key for d in dependencies]
    if len(set(names)) != len(names):
        raise ValueError(f"asset {key!r} names a dependency twice: {names}")
    if key in names:
        raise ValueError(f"asset {key!r} cannot depend on itself")
    if partitions is not None and not isinstance(partitions, PartitionsDefinition):
        raise TypeError(f"partitions= is a partitions definition, got {partitions!r}")
    if freshness is not None and not isinstance(freshness, Freshness):
        raise TypeError(f"freshness= is a Freshness, got {freshness!r}")
    if automation is not None and not isinstance(automation, Automation):
        raise TypeError(f"automation= is an Automation, got {automation!r}")
    if automation is not None and job_name is None:
        raise ValueError(
            f"external asset {key!r} has no materializer for automation to start"
        )
    if code_version is not None and not isinstance(code_version, str):
        raise TypeError(f"code_version= is a str, got {code_version!r}")
    declared = DeclaredAsset(
        key=key,
        deps=dependencies,
        group=group,
        description=description,
        partitions=partitions,
        code_version=code_version,
        freshness=freshness,
        automation=automation,
        job_name=job_name,
        origin=origin,
        ins=ins,
    )
    asset_registry.register(declared)
    return declared


@overload
def asset(target: MaterializerFn | type[Job]) -> DeclaredAsset: ...


@overload
def asset(
    target: None = None,
    *,
    key: str | None = None,
    deps: Sequence[DepSpec] = (),
    group: str | None = None,
    description: str | None = None,
    partitions: PartitionsDefinition | None = None,
    code_version: str | None = None,
    freshness: Freshness | None = None,
    automation: Automation | None = None,
    ins: Mapping[str, InSpec] | None = None,
    result_store: StoredResults | None = None,
) -> Callable[[MaterializerFn | type[Job]], DeclaredAsset]: ...


def asset(
    target: MaterializerFn | type[Job] | None = None,
    *,
    key: str | None = None,
    deps: Sequence[DepSpec] = (),
    group: str | None = None,
    description: str | None = None,
    partitions: PartitionsDefinition | None = None,
    code_version: str | None = None,
    freshness: Freshness | None = None,
    automation: Automation | None = None,
    ins: Mapping[str, InSpec] | None = None,
    result_store: StoredResults | None = None,
) -> DeclaredAsset | Callable[[MaterializerFn | type[Job]], DeclaredAsset]:
    """Declare an asset and register its materializer (see the module
    docstring): ``key`` (default: the function's or class's name), the
    assets it reads (``deps``), its ``group``, ``description``,
    ``partitions``, ``code_version``, ``freshness`` policy and
    ``automation`` condition. A function is called ``fn(ctx, ...)`` with an
    :class:`AssetContext`; a ``Job`` subclass reads ``self.asset`` in its
    ``task(self, ...)``.

    ``ins={"param": "upstream"}`` hands the materializer's parameter
    ``param`` the VALUE of ``upstream``'s latest materialization for the
    partition it reads (``upstream`` joins ``deps`` when not named there; its
    dependency must read one upstream partition -- unpartitioned, identity,
    or a time-window offset between equal partitions -- refused by name when
    the graph syncs otherwise). Every other parameter of the materializer
    without a default is a resource (by annotation, as for a job's task).
    ``result_store=StoredResults(...)`` keeps the asset's values in that
    storage, with only the pointer on the job's result and the
    materialization. Answers the :class:`DeclaredAsset`."""
    if result_store is not None:
        register_result_store(result_store)

    def declare(subject: MaterializerFn | type[Job]) -> DeclaredAsset:
        name = check_asset_key(key if key is not None else subject.__name__)
        job_name = materializer_job_name(name)
        if isinstance(subject, type):
            if not issubclass(subject, Job):
                raise TypeError(
                    f"@asset on a class requires a Job subclass, got {subject!r}"
                )
            values = _check_ins(name, subject.typed_task(), ins or {})
            _register_job(job_name, subject)
            cls = subject
        elif callable(subject):
            parameters = _after_context(subject)
            values = _check_ins(name, parameters, ins or {})
            cls = _function_job(job_name, subject, Job.require_asset, parameters)
        else:
            raise TypeError(
                f"@asset decorates a function or a Job subclass, got {subject!r}"
            )
        cls.asset_key = name
        cls.asset_ins = values
        if result_store is not None:
            cls.result_store = result_store
        return _declared(
            name,
            deps=deps,
            group=group,
            description=description,
            partitions=partitions,
            code_version=code_version,
            freshness=freshness,
            automation=automation,
            job_name=job_name,
            origin=f"{subject.__module__}.{subject.__qualname__}",
            ins=values,
        )

    if target is None:
        return declare
    return declare(target)


def external_asset(
    key: str,
    *,
    deps: Sequence[DepSpec] = (),
    group: str | None = None,
    description: str | None = None,
    partitions: PartitionsDefinition | None = None,
    freshness: Freshness | None = None,
    origin: str | None = None,
) -> DeclaredAsset:
    """Declare an asset produced elsewhere: it has no materializer; its
    events are observations reported through the admin API (``hyper jobs
    assets observe``) and materializations recorded by a job declaring it as
    an outlet (``@job(outlets=[key])``). It is upstream of materialized
    assets like any other, and may carry a freshness policy. ``origin``
    (default: the key) names who holds it."""
    return _declared(
        key,
        deps=deps,
        group=group,
        description=description,
        partitions=partitions,
        code_version=None,
        freshness=freshness,
        automation=None,
        job_name=None,
        origin=origin if origin is not None else f"external.{key}",
    )


def asset_value(asset: str | DeclaredAsset) -> AssetValueRef:
    """A DAG node argument bound to ``asset``'s latest VALUE (its key, or the
    ``@asset``): ``report.node(totals=asset_value(orders_daily))``. Resolved
    when the node's job is claimed, by the resolution an asset's ``ins=``
    uses -- the latest materialization's ``MaterializeResult(value=...)``,
    read back from its store, refused by name when there is none or its
    blocking check failed or has not answered -- for the run's logical
    partition where the asset is time-partitioned (the newest window ended
    at the run's logical instant), and typed by the parameter's annotation.
    It makes no edge: the asset's materializations are outside the run, so a
    DAG started ``on_update`` of the asset reads the value that started it."""
    return AssetValueRef(asset.key if isinstance(asset, DeclaredAsset) else asset)


def asset_check(
    *,
    asset: str | DeclaredAsset,
    name: str | None = None,
    blocking: bool = False,
    description: str | None = None,
) -> Callable[[CheckFn | type[Job]], DeclaredCheck]:
    """Declare a check on ``asset``, run after each materialization of it as
    a node of the materializing run: a function ``fn(ctx, ...)`` (``ctx`` a
    :class:`CheckContext`, then its resources by annotation) or a ``Job``
    subclass reading ``self.asset``,
    answering a :class:`CheckResult`. ``blocking=True``: a failure holds the
    materialization -- the check's node dead-letters, so the run's downstream
    of the asset parks and automation never reads it -- until a re-run check
    passes. Answers the :class:`DeclaredCheck`."""
    asset_key = check_asset_key(
        asset.key if isinstance(asset, DeclaredAsset) else asset
    )
    if not isinstance(blocking, bool):
        raise TypeError(f"blocking= is a bool, got {blocking!r}")

    def declare(subject: CheckFn | type[Job]) -> DeclaredCheck:
        check = name if name is not None else subject.__name__
        if CHECK_NAME.match(check) is None:
            raise ValueError(
                f"a check name is 1-128 letters, digits, '_' or '-', got {check!r}"
            )
        job_name = check_job_name(asset_key, check)
        if isinstance(subject, type):
            if not issubclass(subject, Job):
                raise TypeError(
                    f"@asset_check on a class requires a Job subclass, got {subject!r}"
                )
            _register_job(job_name, subject)
            cls = subject
        elif callable(subject):
            cls = _function_job(
                job_name, subject, Job.require_check, _after_context(subject)
            )
        else:
            raise TypeError(
                f"@asset_check decorates a function or a Job subclass, got {subject!r}"
            )
        cls.asset_key = asset_key
        cls.check_name = check
        declared = DeclaredCheck(
            asset_key=asset_key,
            name=check,
            blocking=blocking,
            job_name=job_name,
            description=description,
            origin=f"{subject.__module__}.{subject.__qualname__}",
        )
        asset_registry.register_check(declared)
        return declared

    return declare


__all__ = [
    "ASSET_KEY",
    "CHECK_NAME",
    "AssetContext",
    "AssetDep",
    "AssetInput",
    "AssetRegistry",
    "Automation",
    "CheckContext",
    "CheckResult",
    "CheckedMaterialization",
    "DeclaredAsset",
    "DeclaredCheck",
    "DuplicateAssetKey",
    "Freshness",
    "InSpec",
    "MaterializeResult",
    "NoAssetContext",
    "asset",
    "asset_check",
    "asset_registry",
    "asset_value",
    "bind_asset_context",
    "check_asset_key",
    "check_context",
    "check_job_name",
    "current_asset",
    "external_asset",
    "materializer_context",
    "materializer_job_name",
    "require_asset",
    "require_check",
]
