"""Resources: the clients and services a job's task is handed, by type.

A task names what it needs by annotating a parameter with its type, as a
route handler does for ``app.provide``::

    @job(name="load_orders")
    class LoadOrders(Job):
        async def task(self, day: str, wh: Warehouse) -> int:
            return await wh.load(day)

    orders = JobQueue(app.db, name="orders")
    orders.provide(Warehouse, connect_warehouse)   # a factory: one per process
    orders.install(app)

The rule that makes ``wh`` a resource and ``day`` an argument is decided from
the signature alone, so the enqueuing process, the DAG declaration and the
worker agree without sharing anything: **job arguments are JSON values**, so a
parameter annotated with a class that cannot be one -- anything but ``str``,
``int``, ``float``, ``bool``, ``None``, ``bytes``, the containers, a
``BaseModel``, an ``Enum``, a ``TypedDict`` or a ``NamedTuple``, the date,
time, decimal and UUID types, ``object`` and ``Any`` -- is a resource
(:func:`resource_params`); ``*args`` and ``**kwargs`` never are.
A resource parameter

* is never an argument: an enqueue, a schedule or a DAG node that passes one
  is refused by name (:func:`refuse_resource_arguments`), and the typed
  enqueue does not count it as missing;
* is injected by the worker when it claims the job, from the providers of the
  queue the worker serves (``JobQueue.provide``) and then the application's
  route providers (``app.provide``, read by ``JobQueue.install``) -- one
  mapping of type to object, as for routes;
* has no provider: the job is dead-lettered at claim, before its task runs,
  naming the parameter and the type (:class:`ResourceUnavailable`) -- unless
  the parameter has a default, which the task then gets.

A provider is the object itself, or a function or class building it (a
factory): sync or ``async``, or a generator / async generator that yields the
resource and closes it after the ``yield``. Factories run once per process
when the queue starts (``JobQueue.start_resources``, which ``install``'s
startup awaits before the workers start) and their generators are closed when
it stops, after its workers drained. A test swaps one with
``queue.provide(Warehouse, FakeWarehouse())`` -- before ``start()``, or by
handing ``resources=`` to the inline runner (:mod:`hyperdjango.jobs.testing`).
"""

from __future__ import annotations

import inspect
import threading
from annotationlib import Format, get_annotations
from collections.abc import AsyncGenerator, Callable, Generator, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any, ForwardRef
from uuid import UUID

from hyperdjango.logging import logger
from hyperdjango.validation.core import BaseModel
lazy from hyperdjango.app import HyperApp

#: The classes a JSON argument can be annotated with -- a parameter annotated
#: with a subclass of one of these takes an argument, never a resource.
#: ``dict`` covers a ``TypedDict``, ``tuple`` a ``NamedTuple``.
VALUE_TYPES: tuple[type, ...] = (
    str,
    int,
    float,
    bool,
    bytes,
    list,
    dict,
    tuple,
    set,
    frozenset,
    type(None),
    BaseModel,
    Enum,
    datetime,
    date,
    time,
    timedelta,
    Decimal,
    UUID,
)

# A resource is an object of any class the application provides: the one
# place in the engine whose values have no type the engine could name, as
# with route DI (``HyperApp._services: dict[type, object]``).
type Resource = object
#: What ``provide`` takes: the resource itself, or a function or class that
#: builds it (sync, async, or a generator yielding it).
type ResourceProvider = Callable[[], Resource] | Resource
#: How a provider is looked up when this process's providers have none: the
#: application's route providers (``HyperApp.get_service``).
type ServiceLookup = Callable[[type], Resource | None]


class ResourceUnavailable(LookupError):
    """A job's task needs a resource this process cannot hand it: no provider
    for its type, or a factory that was not started. Raised at claim, before
    the task runs; the job is dead-lettered naming it."""


class ResourceArgumentRefused(TypeError):
    """An enqueue, a schedule or a DAG node passed an argument for a resource
    parameter: a resource is injected by the worker, never an argument."""


class ResourceConflict(ValueError):
    """Two queues one worker process serves provide the same type with
    different providers: which one a job gets would depend on the queue it
    was claimed from, so the fleet is refused at start, naming both."""


class ResourcesNotStarted(RuntimeError):
    """A queue with factory providers was started before its resources were
    (``await queue.start_resources()``; ``install(app)`` does it)."""


#: The task callable -> its resource parameters, computed once per callable.
_RESOURCE_PARAMS: dict[Callable[..., object], dict[str, type]] = {}
_RESOURCE_PARAMS_LOCK = threading.Lock()


def is_resource_type(annotation: object) -> bool:
    """Whether a parameter annotated ``annotation`` is a resource: a class
    that is not a JSON value type (:data:`VALUE_TYPES`), and not ``object``.
    A union, a generic alias, ``Literal``, ``Any`` or a string are not
    classes, so never resources."""
    return (
        isinstance(annotation, type)
        and annotation is not object
        # typing.Any is a class too: "any value", never a client's type
        and annotation is not Any
        and not issubclass(annotation, VALUE_TYPES)
    )


def _resolved(target: Callable[..., object], name: str, annotation: object) -> object:
    """``annotation`` with a string or forward reference resolved in the
    task's own module; an annotation that does not resolve is left as it is
    (not a class, so not a resource)."""
    if isinstance(annotation, str):
        annotation = ForwardRef(annotation, module=target.__module__)
    if isinstance(annotation, ForwardRef):
        try:
            return annotation.evaluate()
        except NameError:
            logger.debug(
                "task parameter {} of {}: annotation {!r} does not resolve; "
                "taken as an argument",
                name,
                target.__qualname__,
                annotation.__forward_arg__,
            )
            return annotation
    return annotation


def resource_params(target: Callable[..., object]) -> dict[str, type]:
    """The resource parameters of the task callable ``target``, by name, with
    the type each is provided by (:func:`is_resource_type`)."""
    known = _RESOURCE_PARAMS.get(target)
    if known is not None:
        return known
    signature = inspect.signature(target)
    annotations = get_annotations(target, format=Format.FORWARDREF)
    found: dict[str, type] = {}
    for name, parameter in signature.parameters.items():
        # ``upstream_result`` is the worker's own injection (use_result_from);
        # ``*args`` / ``**kwargs`` take arguments, whatever they are annotated
        if (
            name in ("self", "upstream_result")
            or name not in annotations
            or parameter.kind
            in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
        ):
            continue
        annotation = _resolved(target, name, annotations[name])
        if is_resource_type(annotation):
            assert isinstance(annotation, type)
            found[name] = annotation
    with _RESOURCE_PARAMS_LOCK:
        _RESOURCE_PARAMS[target] = found
    return found


def refuse_resource_arguments(
    what: str, target: Callable[..., object], arguments: Mapping[str, object]
) -> None:
    """Refuse ``arguments`` (an enqueue's, a schedule's or a node's) when one
    names a resource parameter of the task ``target``; ``what`` names the job
    in the message."""
    passed = sorted(set(arguments) & set(resource_params(target)))
    if passed:
        kinds = resource_params(target)
        named = ", ".join(f"{name} ({kinds[name].__qualname__})" for name in passed)
        raise ResourceArgumentRefused(
            f"{what}: {named} {'is a resource' if len(passed) == 1 else 'are resources'}"
            ", injected by the worker from the queue's providers "
            "(queue.provide / app.provide), never an argument"
        )


def _is_factory(provider: ResourceProvider) -> bool:
    """A function, method or class builds the resource; anything else is it."""
    return (
        inspect.isfunction(provider)
        or inspect.ismethod(provider)
        or inspect.isclass(provider)
    )


@dataclass(slots=True, eq=False)
class JobResources:
    """The resources a process's workers inject: type -> provider, built once
    per process (:meth:`start`) and closed once (:meth:`stop`). Reads after
    :meth:`start` are lock-free (the built mapping is not written again);
    :meth:`provide` of an instance may replace one at any time (a test's
    override)."""

    #: type -> the resource, or the factory that builds it.
    _providers: dict[type, ResourceProvider] = field(default_factory=dict)
    #: type -> what a factory built (start), or an instance provided.
    _built: dict[type, Resource] = field(default_factory=dict)
    #: The generators of generator factories, closed by stop() in reverse.
    _open: list[AsyncGenerator[Resource] | Generator[Resource]] = field(
        default_factory=list
    )
    #: The application's route providers, consulted after this process's own
    #: (``JobQueue.install`` sets it to ``app.get_service``).
    services: ServiceLookup | None = None
    _started: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def provide(self, kind: type, provider: ResourceProvider) -> None:
        """Provide ``kind`` with ``provider``: the object itself (used as it
        is, never closed here), or a function or class building it, called
        by :meth:`start` -- sync, ``async``, or a (async) generator whose
        ``yield`` is the resource and whose rest runs at :meth:`stop`.
        Providing a type again replaces its provider; a factory only before
        the resources started."""
        if not isinstance(kind, type):
            raise TypeError(f"provide() takes a type to provide, got {kind!r}")
        if not is_resource_type(kind):
            raise TypeError(
                f"{kind.__qualname__} is a JSON value type: a parameter annotated "
                "with it takes an argument, so it cannot be a resource"
            )
        factory = _is_factory(provider)
        with self._lock:
            if factory and self._started:
                raise RuntimeError(
                    f"provide({kind.__qualname__}, <factory>) after the resources "
                    "started: provide an instance to replace a running one, or "
                    "provide factories before the queue starts"
                )
            self._providers[kind] = provider
            if factory:
                self._built.pop(kind, None)
            else:
                self._built[kind] = provider

    @property
    def started(self) -> bool:
        return self._started

    @property
    def needs_start(self) -> bool:
        """Some provider is a factory not yet built."""
        return not self._started and any(
            _is_factory(p) for p in self._providers.values()
        )

    def provided(self) -> tuple[type, ...]:
        """The types this process provides itself, in provide order."""
        return tuple(self._providers)

    async def start(self) -> None:
        """Build every factory's resource, on the calling loop, once; a
        no-op when started. A factory that raises stops the ones built so
        far and propagates."""
        if self._started:
            return
        try:
            for kind, provider in list(self._providers.items()):
                if not _is_factory(provider):
                    continue
                assert callable(provider)
                built = await self._build(provider)
                with self._lock:
                    self._built[kind] = built
        except BaseException:  # blind-except: a factory that failed closes the ones it followed, then propagates
            await self._close_open()
            raise
        self._started = True

    async def _build(self, factory: Callable[[], Resource]) -> Resource:
        if inspect.isasyncgenfunction(factory):
            agen: AsyncGenerator[Resource] = factory()
            built = await anext(agen)
            self._open.append(agen)
            return built
        if inspect.isgeneratorfunction(factory):
            gen: Generator[Resource] = factory()
            built = next(gen)
            self._open.append(gen)
            return built
        built = factory()
        if inspect.isawaitable(built):
            built = await built
        return built

    async def _close_open(self) -> None:
        opened, self._open = self._open, []
        for generator in reversed(opened):
            try:
                if isinstance(generator, AsyncGenerator):
                    await anext(generator)
                else:
                    next(generator)
            except StopAsyncIteration, StopIteration:
                continue
            except Exception:  # blind-except: one resource's teardown failing must not keep the others open; logged with its traceback
                logger.exception("closing a job resource failed")
                continue
            logger.error(
                "a job resource factory yielded more than once; it is left open"
            )

    async def stop(self) -> None:
        """Close what the factories opened (their generators' rest, last
        built first) and forget what they built; the instances provided stay.
        Startable again."""
        await self._close_open()
        with self._lock:
            for kind, provider in self._providers.items():
                if _is_factory(provider):
                    self._built.pop(kind, None)
            self._started = False

    def get(self, kind: type) -> Resource | None:
        """The resource for ``kind``: this process's, else the application's
        route provider's; None when neither provides it. A factory provided
        but not started is :class:`ResourceUnavailable`, by name."""
        built = self._built.get(kind)
        if built is not None:
            return built
        if kind in self._providers:
            raise ResourceUnavailable(
                f"the provider of {kind.__qualname__} is a factory that has not "
                "started: await queue.start_resources() (install(app)'s startup "
                "does) before the workers claim"
            )
        if self.services is not None:
            return self.services(kind)
        return None

    @classmethod
    def combined(
        cls, declared: Mapping[str, JobResources], services: ServiceLookup | None
    ) -> JobResources:
        """One unstarted set holding the providers each queue in ``declared``
        (queue name -> its declarations) provides, for a worker process
        serving them all -- ``hyper jobs worker --app``. The same type
        provided by two queues with different providers is
        :class:`ResourceConflict`, naming both; ``services`` is the
        application's lookup, consulted after them."""
        combined = cls(services=services)
        source: dict[type, str] = {}
        for queue, resources in declared.items():
            for kind, provider in resources._providers.items():
                held = combined._providers.get(kind)
                if held is not None and held is not provider:
                    raise ResourceConflict(
                        f"{kind.__qualname__} is provided differently by queue "
                        f"{source[kind]!r} and queue {queue!r}: a worker serving "
                        "both cannot say which a job gets; provide it once "
                        "(app.provide) or serve the queues from separate workers"
                    )
                combined.provide(kind, provider)
                source[kind] = queue
        return combined

    def overlaid(self, overrides: Mapping[type, Resource]) -> JobResources:
        """A started copy whose ``overrides`` replace these resources (the
        inline runner's ``resources=``): the built ones and the application
        lookup are shared, nothing is built or closed by the copy."""
        copy = JobResources(services=self.services)
        copy._providers = dict(self._providers)
        copy._built = dict(self._built)
        for kind, value in overrides.items():
            if not isinstance(kind, type):
                raise TypeError(f"resources= is keyed by type, got {kind!r}")
            copy._providers[kind] = value
            copy._built[kind] = value
        copy._started = True
        return copy


@dataclass(slots=True)
class DeclaredResources:
    """What each queue an application installed (``JobQueue.install``)
    declared, by queue name -- kept with the application's own providers
    (``app.provide``), so a standalone ``hyper jobs worker --app`` reads the
    providers from the one place the application states them."""

    by_queue: dict[str, JobResources] = field(default_factory=dict)


def declared_resources(app: HyperApp) -> DeclaredResources:
    """What ``app``'s installed queues declared (empty when none)."""
    found = app.get_service(DeclaredResources)
    return found if isinstance(found, DeclaredResources) else DeclaredResources()


def inject_resources(
    what: str,
    target: Callable[..., object],
    kwargs: Mapping[str, object],
    resources: JobResources | None,
) -> dict[str, object]:
    """``kwargs`` with each resource parameter of the task ``target`` set to
    its resource from ``resources``. :class:`ResourceUnavailable`, naming the
    parameter and the type, for a resource parameter without a default that
    nothing provides, and for stored arguments that name one."""
    needed = resource_params(target)
    if not needed:
        return dict(kwargs)
    passed = sorted(set(kwargs) & set(needed))
    if passed:
        raise ResourceUnavailable(
            f"{what}: its stored arguments name the resource parameter(s) "
            f"{passed}; a resource is injected, never stored"
        )
    signature = inspect.signature(target)
    injected = dict(kwargs)
    for name, kind in needed.items():
        resource = None if resources is None else resources.get(kind)
        if resource is not None:
            injected[name] = resource
        elif signature.parameters[name].default is inspect.Parameter.empty:
            raise ResourceUnavailable(
                f"{what}: task parameter {name!r} needs a {kind.__qualname__} and "
                f"nothing in this process provides one: "
                f"queue.provide({kind.__qualname__}, ...) on the queue its workers "
                "serve, or app.provide on the application that installs it"
            )
    return injected


__all__ = [
    "VALUE_TYPES",
    "JobResources",
    "ResourceArgumentRefused",
    "ResourceProvider",
    "ResourceUnavailable",
    "ResourcesNotStarted",
    "inject_resources",
    "is_resource_type",
    "refuse_resource_arguments",
    "resource_params",
]
