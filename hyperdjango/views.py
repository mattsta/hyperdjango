"""
Generic class-based views for common patterns.

Provides a View base class with HTTP method dispatch and specialized views
for list, detail, create, update, and delete operations.

Usage:
    from hyperdjango.views import ListView, DetailView, CreateView

    class UserList(ListView):
        model = User
        per_page = DEFAULT_PAGE_SIZE

    class UserDetail(DetailView):
        model = User

    class UserCreate(CreateView):
        model = User
        fields = ["name", "email"]
        success_url = "/users"

    # Register with app
    app.route("/users", methods=["GET"])(UserList.as_view())
    app.route("/users/{id:int}", methods=["GET"])(UserDetail.as_view())
    app.route("/users/new", methods=["GET", "POST"])(UserCreate.as_view())
"""

import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from types import FunctionType
from typing import Any, ClassVar

from hyperdjango.conf import DEFAULT_PAGE_SIZE, get_setting
from hyperdjango.exceptions import PathParamValue, require_path_param
from hyperdjango.immortal import (
    immortal,
    immortalize_values,
    object_setattr,
    pin_class,
    pin_descriptors,
)
from hyperdjango.limits import bounded_int, max_limit, max_offset
from hyperdjango.mrobind import bind_mro_successor
from hyperdjango.paginator import Paginator
from hyperdjango.response import Response, allow_header

# ── The callable as_view() returns ────────────────────────────────────────────
#
# Between the router and a handler body sits whatever `as_view()` handed back,
# and every request to a class-based route runs through it. It used to be a
# closure, which meant that on the way to the handler each request read the
# view class, the initkwargs, the action map, the parent lookup and the
# pre-resolved dispatch table out of CLOSURE CELLS — one cell per name, created
# once at registration and shared by every thread that dispatches afterwards.
# A shared cell does not parallelise even when what it holds is immortal
# (11.3 M reads/s against 182 M/s for the identical value read as a name whose
# value is pinned), so the dispatch layer capped the whole REST path: a ViewSet
# action measured 0.94 M dispatches/s at twenty-four threads, 1.91x, thirty per
# cent of this machine's own control.
#
# So the callable is compiled instead, the same way a serializer's plan getters
# are. Everything decided at registration goes into a frozen plan object; the
# generated trampoline reads the plan and the dispatch function as NAMES in its
# own small pinned namespace, and the dispatch body — which is ordinary
# module-level code, with ordinary module globals, so patching a name in this
# module still reaches it — takes the plan as an argument and reads its fields
# off a local.

#: Marker key placed in every namespace a view trampoline is compiled into. It
#: is what tells one of these small generated tables — which may be pinned
#: whole — from a module's own globals, which must not be.
VIEW_NAMESPACE_MARKER = "__hyper_view_trampoline_ns__"

#: What a plan carries in place of a method table when its registration does
#: not read one. Nothing reads it — the body such a registration gets calls
#: the class's dispatch instead — so one shared empty mapping serves them all.
_NO_RESOLVED_TABLE: dict[str, tuple[Any, bool]] = {}

#: The whole generated function. Fixed text with nothing interpolated into it:
#: what varies between two registrations is the VALUES bound in the namespace
#: it is compiled into, not the code.
_TRAMPOLINE_SOURCE = (
    "def view(request, **kwargs):\n    return _dispatch(_plan, request, kwargs)\n"
)

#: The constructor compiled for a registration that passed initkwargs. Fixed
#: text again; the names it reads live in the pinned namespace it is compiled
#: into. ``dict(_items)`` builds the calling thread's OWN mapping out of a
#: pinned tuple of pairs, so the ``**`` below unpacks something nobody else
#: holds — see :func:`view_constructor` for why that matters.
_CONSTRUCTOR_SOURCE = "def construct():\n    return _cls(**dict(_items))\n"

#: The ``dispatch`` compiled for one view class. Fixed text; ``_resolved`` is
#: that class's own method table, bound in the pinned namespace this is
#: compiled into, so the per-request read is a global whose value is immortal
#: — no attribute read on the instance, none on its class, and nothing shared
#: between two view classes. See :func:`compile_view_dispatch`.
_DISPATCH_SOURCE = (
    "async def dispatch(self, request, **kwargs):\n"
    "    entry = _resolved.get(request.method.lower())\n"
    "    if entry is None:\n"
    "        return self.http_method_not_allowed(request)\n"
    "    handler, is_async = entry\n"
    "    if is_async:\n"
    "        return await handler(self, request, **kwargs)\n"
    "    return handler(self, request, **kwargs)\n"
)


def view_constructor(view_class: type, initkwargs: dict[str, Any]):
    """Return the zero-argument callable a dispatch uses to build its view.

    ``as_view`` used to hand the dispatch body a class and a mapping, and every
    request ran ``plan.view_class(**plan.initkwargs)``. A ``**`` unpack does
    not pass the mapping through: it COPIES it into the fresh keyword
    dictionary the call builds, and copying a dictionary on a free-threaded
    build takes that dictionary's own lock. One registration mapping, shared by
    every thread that ever dispatches that route, therefore serialised the
    construction of every view in the process — measured at 0.90x across
    twenty-four threads, thirteen per cent of this machine's control, against
    84 % for the identical unpack over a mapping each thread owned. Pinning the
    mapping does not help and is not supposed to: what contends is the lock the
    copy takes, not a reference count, and the pinned mapping measured 1.13x.

    So the mapping never reaches a call site. A registration that passed no
    initkwargs — nearly all of them — gets the class ITSELF as its constructor,
    and the dispatch calls it with no arguments at all, which is the fastest
    shape there is. A registration that did pass some gets a compiled
    constructor whose pinned namespace holds the class and the kwargs as a
    tuple of pairs; it rebuilds a private mapping per call, which costs an
    allocation and scales, instead of sharing one, which costs nothing and does
    not.

    The class is still called with keywords either way, so a view class that
    declares a real ``__init__`` signature keeps receiving exactly what
    ``as_view`` was given.
    """
    if not initkwargs:
        return view_class
    items = tuple(initkwargs.items())
    namespace: dict[str, Any] = {
        VIEW_NAMESPACE_MARKER: True,
        "_cls": view_class,
        "_items": items,
    }
    exec(_CONSTRUCTOR_SOURCE, namespace)  # noqa: S102 — fixed text, nothing interpolated
    construct = namespace["construct"]
    # Everything the constructor reads is decided at registration and lives for
    # the process: the namespace, the pair tuple, and each name and value in it.
    immortal(items)
    for pair in items:
        immortal(pair)
        immortal(pair[0])
        immortal(pair[1])
    immortal(namespace)
    return construct


def compile_view_trampoline(dispatch, plan):
    """Compile the callable ``as_view`` returns for ``dispatch`` and ``plan``.

    The body is ``return`` rather than ``await``: ``dispatch`` is an async
    function, so calling it builds the dispatch coroutine and handing that
    straight back puts no extra coroutine object and no extra frame in front of
    every request. Every caller that has to decide whether to await a handler
    asks :func:`inspect.iscoroutinefunction`, so the function is marked as the
    coroutine function it behaves as — the router reads that once at
    registration, and the native dispatch path tests the returned object.

    The namespace is pinned with the plan inside it, which is what makes the
    two reads free: a global whose value is immortal is the cheapest read this
    interpreter has. Both are process-lifetime — a registered route lives for
    the process — so pinning them leaks nothing.
    """
    namespace: dict[str, Any] = {
        VIEW_NAMESPACE_MARKER: True,
        "_dispatch": dispatch,
        "_plan": plan,
    }
    exec(_TRAMPOLINE_SOURCE, namespace)  # noqa: S102 — fixed text, nothing interpolated
    view = namespace["view"]
    inspect.markcoroutinefunction(view)
    immortal(namespace)
    immortal(plan)
    return view


def resolve_dispatch_table(
    cls: type,
) -> dict[str, tuple[FunctionType, bool]] | None:
    """Return the handler each HTTP method names on ``cls``, or None.

    One entry per name in ``cls.http_method_names`` that any class on the MRO
    implements, holding the function itself and whether it is a coroutine
    function. Both answers are decided by the class statement, so both are
    settled here rather than per request.

    None means this class cannot be answered from a table: one of the names
    resolves to something that is not a plain function — a property, a
    ``staticmethod``, a callable object, a ``partial`` — which a bound lookup
    handles and an unbound call does not. Such a class keeps the lookup
    dispatch, :func:`_dispatch_by_lookup`.
    """
    resolved: dict[str, tuple[FunctionType, bool]] = {}
    for name in cls.http_method_names:
        for klass in cls.__mro__:
            if name in klass.__dict__:
                handler = klass.__dict__[name]
                if not isinstance(handler, FunctionType):
                    return None
                resolved[name] = (handler, inspect.iscoroutinefunction(handler))
                break
    return resolved


def compile_view_dispatch(resolved: dict[str, tuple[FunctionType, bool]]):
    """Compile the ``dispatch`` one view class uses, over its own table.

    ``View.dispatch`` used to ask two questions per request that have the same
    answer every time: which function this HTTP method names on this class, and
    whether it is a coroutine function. It asked them with ``getattr`` and
    ``inspect.iscoroutinefunction`` — the first builds a bound method and takes
    a reference on the shared function it found, the second reaches a module
    object and the function bound on it, both of them objects every thread in
    the process shares. A view behind one of the guard mixins had no way past
    that: its class overrides ``dispatch``, so the registration could not use
    the pre-resolved body, and the guard handed the request straight into those
    two lookups. Measured on this platform, such a view read a third of the
    machine's control at twenty-four threads while the same view without a
    guard read the control.

    Storing the table on the class does not by itself fix it, because one
    ``dispatch`` body shared by every view class reads it through an attribute
    of a different class on every route and stops specialising. So the body is
    compiled per class instead, the way the trampoline and the serializer
    plans are: the table is a name in the small namespace this function is
    compiled into, that namespace is pinned, and a global whose value is
    immortal is the cheapest read this interpreter has. Nothing on the path
    reads an attribute of a shared object.

    The table and the namespace are process-lifetime — one per view class
    statement — and so are the pairs in it, which is what the lookup returns.
    The 405 still goes through ``http_method_not_allowed`` so an override of
    THAT is honoured, and a method the class does not implement is simply
    absent from the table, which is the same answer the lookup gave.
    """
    namespace: dict[str, Any] = {
        VIEW_NAMESPACE_MARKER: True,
        "_resolved": resolved,
    }
    exec(_DISPATCH_SOURCE, namespace)  # noqa: S102 — fixed text, nothing interpolated
    dispatch = namespace["dispatch"]
    immortal(resolved)
    immortalize_values(resolved)
    immortal(namespace)
    return dispatch


def pin_view_class(cls: type) -> None:
    """Pin a registered view class, its bases, and the configuration they hold.

    :func:`~hyperdjango.immortal.pin_class` pins a class, its MRO, and the
    process-lifetime constants in THAT class's own dict. A view reads almost
    none of its configuration out of its own dict: ``permission_classes``,
    ``authentication_classes``, ``throttle_classes``, ``parser_classes``,
    ``renderer_classes``, ``metadata_class`` and ``http_method_names`` are
    declared on a base, and a subclass that does not override one gets the
    base's object through an instance read that misses, walks the MRO and hands
    back what it finds there. Pinning the subclass alone therefore left every
    one of those objects ordinary, and an ordinary shared object read per
    request is the one shape this interpreter cannot parallelise: reading
    ``permission_classes`` — a one-element tuple declared on ``ViewSet`` —
    measured 20.9 M/s on one thread and 3.7 M/s at 0.18x across twenty-four,
    the extra threads taking work away, while the three attributes beside it
    whose values were already immortal ran at 74–118 % of this machine's
    control.

    So every class in a registered view's MRO is pinned, not just the leaf.
    All of them are process-lifetime — each is a class statement that ran at
    import — and so is every CLASS one of their bodies names, which
    ``pin_class`` deliberately leaves alone: a configuration slot holding a
    serializer, a paginator, a metadata or a versioning class is read per
    request and the class it holds is stored in the call that read makes. Lists
    are pinned here for the same reason and with the same care ``pin_class``
    takes over dicts — the list object and the constants in it today, which is
    what ``method not in self.http_method_names`` reads on every dispatch.
    """
    # A view reaches a good deal of itself off a base through a classmethod or
    # a property, and those wrappers are ordinary objects — the deferred
    # reference counting a plain function gets stops at the wrapper.
    pin_descriptors(cls)
    for klass in cls.__mro__:
        pin_class(klass)
        for value in klass.__dict__.values():
            if isinstance(value, type):
                pin_class(value)
            elif isinstance(value, list):
                immortal(value)
                for member in value:
                    if isinstance(member, (str, bytes, int, float, tuple)):
                        immortal(member)


@dataclass(frozen=True, slots=True, init=False)
class ViewDispatch:
    """What :meth:`View.as_view`'s callable needs, decided at registration.

    Frozen because nothing about a registered route changes afterwards, and
    written out rather than generated because a generated frozen constructor
    reaches ``object.__setattr__`` through a closure cell once per field.
    """

    view_class: type
    initkwargs: dict[str, Any]
    construct: Any
    dispatch: Any
    resolved: dict[str, tuple[Any, bool]]
    allow: str

    def __init__(
        self,
        view_class: type,
        initkwargs: dict[str, Any],
        construct: Any,
        dispatch: Any,
        resolved: dict[str, tuple[Any, bool]],
        allow: str,
    ) -> None:
        object_setattr(self, "view_class", view_class)
        object_setattr(self, "initkwargs", initkwargs)
        object_setattr(self, "construct", construct)
        object_setattr(self, "dispatch", dispatch)
        object_setattr(self, "resolved", resolved)
        object_setattr(self, "allow", allow)


async def _dispatch_view(plan: ViewDispatch, request, kwargs):
    """The body of the callable :meth:`View.as_view` returns.

    The general shape: build the view and hand the request to the ``dispatch``
    this registration resolved, whichever one the class ended up with.
    Registered for a class that overrides ``dispatch`` — every guarded view —
    and for the one registration shape a table cannot describe, an initkwarg
    named after an HTTP method.

    The dispatch is read off the plan rather than off the view, because the
    plan is the same type on every route and the view is not: an attribute of
    the instance would be a read this interpreter re-specialises per view
    class, and the plan's is a slot it never has to.
    """
    self = plan.construct()
    self.request = request
    self.kwargs = kwargs
    return await plan.dispatch(self, request, **kwargs)


async def _dispatch_view_resolved(plan: ViewDispatch, request, kwargs):
    """The body registered for a class that inherits ``View.dispatch``.

    ``View.dispatch`` asks two questions per request that have the same answer
    every time: which function this HTTP method names on this class, and
    whether it is a coroutine function. Both are decided by the class, so both
    are decided at registration here — the same thing the ViewSet and
    GenericAPIView paths have always done — and the body that runs per request
    reads the answer out of a pinned table.

    This body runs only when the class inherits ``View.dispatch`` unchanged, so
    a subclass that overrides ``dispatch`` still gets called through it, and
    ``View.dispatch`` itself keeps working for anyone calling it directly or
    through ``super()``. The 405 still goes through ``http_method_not_allowed``
    so that an override of THAT is honoured too.
    """
    self = plan.construct()
    self.request = request
    self.kwargs = kwargs
    resolved = plan.resolved.get(request.method.lower())
    if resolved is None:
        return self.http_method_not_allowed(request)
    handler, is_async = resolved
    if is_async:
        return await handler(self, request, **kwargs)
    return handler(self, request, **kwargs)


def _initkwargs_shadow_a_handler(cls: type, initkwargs: dict[str, Any]) -> bool:
    """Whether a registration stores something named after an HTTP method.

    ``View.__init__`` assigns every initkwarg to the instance, so an initkwarg
    called ``get`` is found on the view before the class's own ``get`` is. No
    table built from the class can describe that, and it is the one shape that
    still needs the lookup dispatch.
    """
    method_names = cls.http_method_names
    return any(name in method_names for name in initkwargs)


def _resolve_view_methods(
    cls: type, initkwargs: dict[str, Any]
) -> dict[str, tuple[Any, bool]] | None:
    """The method table :func:`_dispatch_view_resolved` reads, or None.

    None means this registration keeps the general body, and there are three
    reasons for it, each of which is a way this registration answers a request
    with something other than a straight table lookup:

    * the class overrides ``dispatch`` — every guarded view — so a guard runs
      first and decides whether the handler runs at all;
    * an initkwarg is named after an HTTP method, so ``View.__init__`` stores
      it on the instance and a lookup finds it there rather than on the class;
    * the class's table could not be resolved at all, because a name in
      ``http_method_names`` is not a plain function on it.

    Only the first two reach a handler through a table nonetheless: the class
    resolved one when the class statement ran, and the ``dispatch`` the general
    body calls ends in it. What None selects is the body, not the lookup.
    """
    if cls.dispatch is not View.dispatch:
        return None
    if _initkwargs_shadow_a_handler(cls, initkwargs):
        return None
    return cls._dispatch_resolved


def _shadowing_registration_class(cls: type) -> type:
    """A subclass of ``cls`` whose table dispatch is the per-request lookup.

    For a registration whose initkwargs shadow a handler on a class that runs
    something before its table. The subclass is built once, at registration,
    so its class statement machinery — the guards compiling themselves, the
    table dispatch — runs exactly as for a user's subclass, and the only
    difference is where the chain ends. It lives as long as the route does,
    so it is pinned the same way the registered class is.
    """
    sub = type(
        cls.__name__,
        (cls,),
        {
            "__module__": cls.__module__,
            "__qualname__": cls.__qualname__,
            "_view_dispatch_by_lookup": True,
        },
    )
    pin_view_class(sub)
    return sub


async def _dispatch_by_lookup(self, request, **kwargs):
    """Dispatch by looking the handler up on the view, per request.

    The shape every class-based view used before the table, kept for the two
    cases a table cannot describe: a class whose handler table could not be
    resolved — a name in ``http_method_names`` that is a property, a
    ``staticmethod`` or any other non-function — and a registration whose
    initkwargs store something named after an HTTP method on the instance,
    which a lookup finds and a table cannot see.

    It is not on any other view's request path. ``getattr`` builds a bound
    method and takes a reference on the shared function it found, and
    ``inspect.iscoroutinefunction`` reaches a module and the function bound on
    it; both are objects every thread shares, and both answer the same thing on
    every request to the same class.
    """
    method = request.method.lower()
    if method not in self.http_method_names:
        return self.http_method_not_allowed(request)

    # dynamic-attr: dispatch to a handler named by the runtime HTTP method; the subclass may not define it
    handler = getattr(self, method, None)
    if handler is None:
        return self.http_method_not_allowed(request)

    if inspect.iscoroutinefunction(handler):
        return await handler(request, **kwargs)
    return handler(request, **kwargs)


def _bind_base_dispatch(cls: type, owner: type, slot: str) -> None:
    """Resolve the ``dispatch`` that follows ``owner`` on ``cls``'s MRO.

    :func:`~hyperdjango.mrobind.bind_mro_successor` finds the implementation a
    zero-argument ``super()`` in ``owner.dispatch`` would have found. When that
    is another guard, or a view's own override, it is what the guard must hand
    on to. When it is the base ``View.dispatch``, the guard hands on to the
    dispatch this class compiled for its own method table instead — the same
    implementation, reached without the one attribute read that would have to
    re-specialise for every view class in the process.
    """
    bind_mro_successor(cls, owner, "dispatch", slot)
    if cls.__dict__.get(slot) is not View.dispatch:
        return
    generated = cls.__dict__.get("_view_generated_dispatch")
    if generated is None:
        return
    # dynamic-attr: the slot name is this call's argument — one helper serves
    # both guard mixins, so the name cannot be written literally here.
    setattr(cls, slot, generated)


# ── Each guarded class compiles its own guard ────────────────────────────────
#
# A guard mixin's own ``dispatch`` is one function shared by every view class
# it is composed into, and it reaches what follows it through
# ``type(self)._slot`` — an attribute of a DIFFERENT class on every route. The
# interpreter specialises that read against the last class it saw and
# deoptimises on the next, and a thread serving a mixed route table sees a
# different class on almost every request; the read then runs the generic
# path, which on a free-threaded build locks the class it reads. Five guarded
# views dispatched in turn measured half this machine's control at
# twenty-four threads while one guarded view measured the control.
#
# So each guarded class compiles the guard for itself, the way it compiles its
# method table dispatch: the implementation that follows the guard on this
# class's MRO and the guard's parameters are names in a small pinned namespace,
# fixed when the class statement ran. Nothing on the path reads the view's
# class. Stacked guards chain compiled to compiled; the registration hands the
# request to the outermost one.
#
# The mixins' own ``dispatch`` stays as it was, for everything that does not
# come through a registration — a user's ``dispatch`` override reaching the
# guard through ``super()``, and a direct ``view.dispatch(request)`` call.

#: The initkwargs that reconfigure a guard the compiled chain fixed at class
#: creation. A registration passing one keeps the mixins' own dispatch, which
#: reads the parameter off the view per request. ``login_url`` is not here: the
#: compiled login guard asks the view for its login URL on a refusal, so an
#: initkwarg or a ``_get_login_url`` override is honoured either way.
_GUARD_PARAMETERS: frozenset[str] = frozenset({"permission_required"})

#: The login guard, compiled per class. Fixed text; ``_base`` is what follows
#: the guard on that class's MRO and ``_Response`` the response class, both
#: bound in the pinned namespace it is compiled into.
_LOGIN_GUARD_SOURCE = (
    "async def dispatch(self, request, **kwargs):\n"
    "    user = request.user\n"
    "    if user is None or not user.is_authenticated:\n"
    "        return _Response.redirect(self._get_login_url(), status=302)\n"
    "    return await _base(self, request, **kwargs)\n"
)

#: The permission guard, compiled per class. ``_perms`` is the class's
#: ``permission_required`` as a tuple, resolved when the class statement ran.
_PERMISSION_GUARD_SOURCE = (
    "async def dispatch(self, request, **kwargs):\n"
    "    user = request.user\n"
    "    if user is None:\n"
    "        return _Response.error(401, 'Authentication required')\n"
    "    for perm in _perms:\n"
    "        if not user.has_perm(perm):\n"
    "            return _Response.error(403, 'Permission denied')\n"
    "    return await _base(self, request, **kwargs)\n"
)


def _resolve_permissions(
    value: str | list[str] | tuple[str, ...],
) -> tuple[str, ...] | None:
    """A class's ``permission_required`` as the tuple the compiled guard checks.

    None for anything the mixin's own dispatch would read differently per
    instance — a property, a descriptor, a non-string member — which keeps that
    class on the mixin's own dispatch.
    """
    if isinstance(value, str):
        return (value,) if value else ()
    if isinstance(value, (list, tuple)) and all(isinstance(p, str) for p in value):
        return tuple(value)
    return None


def _compile_guard(
    cls: type, slot: str, source: str, parameters: dict[str, tuple[str, ...]]
) -> FunctionType | None:
    """Compile one guard's ``dispatch`` for ``cls``, or None when it has no base.

    The base is what :func:`_bind_base_dispatch` put in ``slot``; when that is
    another guard's own dispatch — two guards stacked — the other guard's
    COMPILED function for this class is used instead, so the chain never passes
    through a shared body. The inner guard's hook ran first (each hook calls
    its base's before binding), so that function is already on the class.
    """
    base = cls.__dict__.get(slot)
    if base is None:
        return None
    inner_slot = _GUARD_COMPILED_SLOTS.get(base)
    if inner_slot is not None:
        inner = cls.__dict__.get(inner_slot)
        if inner is not None:
            base = inner
    namespace: dict[str, Any] = {
        VIEW_NAMESPACE_MARKER: True,
        "_base": base,
        "_Response": Response,
    }
    namespace.update(parameters)
    exec(source, namespace)  # noqa: S102 — fixed text, nothing interpolated
    dispatch = namespace["dispatch"]
    # Pinned for the reason the mixin hooks' names are (hyperdjango/mrobind.py):
    # a name built at run time is an ordinary string, and every request this
    # ``async def`` dispatches builds a coroutine that takes a reference on it.
    dispatch.__qualname__ = immortal(f"{cls.__qualname__}.dispatch")
    immortalize_values(parameters)
    immortal(namespace)
    return dispatch


class View:
    """Base class for class-based views.

    Dispatches to get(), post(), put(), patch(), delete() based on request method.
    Subclass and override the method handlers you need.
    """

    http_method_names = ["get", "head", "post", "put", "patch", "delete", "options"]

    #: The handler each HTTP method names on this class, resolved when the
    #: class statement ran. None for a class whose names do not all resolve to
    #: plain functions — see :func:`resolve_dispatch_table`.
    _dispatch_resolved: ClassVar[dict[str, tuple[FunctionType, bool]] | None]

    #: The ``dispatch`` compiled over that table, or None when there is none.
    #: One per view class, pinned with its namespace for the process.
    _view_generated_dispatch: ClassVar[Callable[..., Awaitable[Response]] | None]

    #: On a guarded class, the outermost guard compiled for it — what a
    #: registration hands requests to. Read from the class's own dict only.
    _guard_entry_dispatch: ClassVar[Callable[..., Awaitable[Response]] | None]

    def __init_subclass__(cls, **kwargs) -> None:
        """Resolve this class's method table, and compile its dispatch.

        Every view class gets both, whether it is guarded or not: a class that
        overrides ``dispatch`` cannot use the pre-resolving registration body,
        but the guard it runs still has to hand the request on to something,
        and that something is this — so a guarded view no longer pays a
        ``getattr`` and an ``inspect`` call per request for an answer its class
        statement already fixed.

        A handler added to the class after the class statement is not picked
        up, the same contract ``dispatch_methods`` and both REST dispatch paths
        have for a handler added after registration.
        """
        super().__init_subclass__(**kwargs)
        resolved = resolve_dispatch_table(cls)
        cls._dispatch_resolved = resolved
        if cls.__dict__.get("_view_dispatch_by_lookup", False):
            # A registration-time subclass for initkwargs that shadow a
            # handler (see ``_shadowing_registration_class``): whatever runs
            # first — a guard chain, a ``dispatch`` override — must end in the
            # per-request lookup, which is what finds the instance's handler.
            cls._view_generated_dispatch = _dispatch_by_lookup
        else:
            cls._view_generated_dispatch = (
                None if resolved is None else compile_view_dispatch(resolved)
            )

    def __init__(self, **kwargs):
        for key, value in kwargs.items():
            # dynamic-attr: Django-style CBV init — assigns arbitrary caller-supplied initkwargs as instance attributes
            setattr(self, key, value)

    def path_param(self, name: str) -> PathParamValue:
        """The path parameter ``name`` this request's route captured.

        Raises :class:`MissingPathParameterError` when the route captured no
        such parameter — never ``None``, which a query would read as a filter
        for rows with no value there.
        """
        return require_path_param(type(self).__name__, self.kwargs, name)

    @classmethod
    def as_view(cls, **initkwargs):
        """Return an async handler function for this view class.

        Usage:
            app.route("/path")(MyView.as_view())
        """
        # The class is instantiated per request below and read through its class
        # attributes (model, template_name, per_page, success_url) — and through
        # the bases they are declared on — so the whole MRO is pinned here, at
        # registration, where every one of those classes is process-lifetime.
        pin_view_class(cls)
        resolved = _resolve_view_methods(cls, initkwargs)
        dispatch_methods = cls.dispatch_methods()
        # A registration that stores something named after an HTTP method on
        # the view is the one shape no table describes, so it — and only it —
        # keeps looking the handler up per request. Everything else hands the
        # request to the class's own dispatch, which is the guard chain for a
        # guarded view and the class's compiled table dispatch for the rest.
        # A guarded class compiled that chain for itself when its class
        # statement ran; the registration hands the request straight to it,
        # unless the initkwargs reconfigure a guard the compiled chain fixed.
        #
        # A class that runs something before its table — a guard, a
        # ``dispatch`` override — keeps running it when a registration shadows
        # a handler: the request goes through a registration-time subclass
        # whose chain ends in the lookup instead of the class's table. Handing
        # such a registration straight to the lookup skipped the guard, so an
        # anonymous request reached a ``LoginRequiredMixin`` view's handler.
        view_cls = cls
        if resolved is None and _initkwargs_shadow_a_handler(cls, initkwargs):
            if cls.dispatch is View.dispatch:
                dispatch = _dispatch_by_lookup
            else:
                view_cls = _shadowing_registration_class(cls)
                entry = view_cls.__dict__.get("_guard_entry_dispatch")
                if entry is not None and _GUARD_PARAMETERS.isdisjoint(initkwargs):
                    dispatch = entry
                else:
                    dispatch = view_cls.dispatch
        else:
            entry = cls.__dict__.get("_guard_entry_dispatch")
            if entry is not None and _GUARD_PARAMETERS.isdisjoint(initkwargs):
                dispatch = entry
            else:
                dispatch = cls.dispatch
        plan = ViewDispatch(
            view_cls,
            immortal(initkwargs),
            view_constructor(view_cls, initkwargs),
            dispatch,
            resolved if resolved is not None else _NO_RESOLVED_TABLE,
            immortal(allow_header(dispatch_methods)),
        )
        view = compile_view_trampoline(
            _dispatch_view if resolved is None else _dispatch_view_resolved, plan
        )

        # The class's own name strings, pinned. A class statement's names are
        # interned constants, but a class built with ``type()`` — a
        # registration-time subclass, a generated view — carries ordinary
        # strings, and a function holding one hands it to anything that copies
        # it: a ``functools.wraps`` decorator's ``async def`` wrapper builds a
        # coroutine per request that takes a reference on its name and
        # qualified name. The route lives for the process, so its names do too.
        view.__name__ = immortal(cls.__name__)
        view.__qualname__ = immortal(cls.__qualname__)
        view.view_class = cls
        # The methods this view really dispatches, published so the OpenAPI
        # generator documents a 405 exactly where one is answered — a route
        # registered under a method the class does not implement — and nowhere
        # else.
        view.dispatch_methods = dispatch_methods
        return view

    @classmethod
    def dispatch_methods(cls) -> frozenset[str]:
        """The lower-cased HTTP methods this class implements a handler for."""
        return frozenset(
            name
            for name in cls.http_method_names
            if any(name in klass.__dict__ for klass in cls.__mro__)
        )

    async def dispatch(self, request, **kwargs):
        """Route to the right method handler based on request.method.

        The answer comes out of the table this class resolved when its class
        statement ran. This is what a user's ``dispatch`` override reaches
        through ``super()``, and what anyone calling ``view.dispatch(request)``
        directly reaches; a guard mixin hands on to the class's compiled
        dispatch directly and does not come through here at all.

        The read is of ``type(self)`` rather than of a name in this function's
        own namespace, because this one body serves every view class in the
        process. A class whose table could not be resolved falls back to
        looking the handler up on the view.
        """
        generated = type(self)._view_generated_dispatch
        if generated is None:
            return await _dispatch_by_lookup(self, request, **kwargs)
        return await generated(self, request, **kwargs)

    def http_method_not_allowed(self, request):
        """Return 405 Method Not Allowed."""
        # Unified error contract: {"detail", "status"} (+ Allow header), routed
        # through the same mapper every other boundary uses, with the Allow
        # value built by the one helper every 405 producer shares.
        return Response.error(
            405,
            "Method not allowed",
            headers={"Allow": allow_header(type(self).dispatch_methods())},
        )

    def serialize_object(self, obj) -> dict[str, object]:
        """Convert a Model instance to a dict via to_dict().

        Respects Field(exclude=True) — sensitive fields like password_hash
        are automatically omitted. Override in subclasses for custom output.
        """
        return obj.to_dict()

    async def head(self, request, **kwargs):
        """Default HEAD implementation: call GET, return without body."""
        return await self.get(request, **kwargs)


# ``__init_subclass__`` does this for every subclass; the base class does not
# get its own hook called, and an instance of ``View`` itself dispatches too.
View._dispatch_resolved = resolve_dispatch_table(View)
View._view_generated_dispatch = compile_view_dispatch(View._dispatch_resolved)


class ListView(View):
    """Display a paginated list of model instances.

    Attributes:
        model: The Model class to query
        queryset: Override to provide a custom queryset
        per_page: Items per page (default: 25, 0 = no pagination)
        ordering: Default ordering (e.g., "-created_at")
        template_name: Template to render (if using template response)
        context_object_name: Name for the object list in context (default: "object_list")
    """

    model = None
    queryset = None
    per_page: int = DEFAULT_PAGE_SIZE
    ordering: str | None = None
    template_name: str | None = None
    context_object_name: str = "object_list"

    def get_queryset(self):
        """Return the queryset to paginate."""
        if self.queryset is not None:
            return self.queryset
        if self.model is not None:
            qs = self.model.objects
            if self.ordering:
                qs = qs.order_by(self.ordering)
            return qs
        raise ValueError("ListView requires either 'model' or 'queryset'")

    async def get(self, request, **kwargs):
        """Handle GET: return paginated list."""
        qs = self.get_queryset()

        # Apply request filters
        qs = self.apply_filters(qs, request)

        if self.per_page > 0:
            # ListView answers JSON — an API surface — so it reads its page the
            # way REST does. A ?page= that does not parse, or names no page any
            # listing can reach (past REQUEST_MAX_OFFSET), is the 400 naming
            # ``page``, never read as page 1; a page past the end is EmptyPage
            # (404): a client paging forward learns it ran off the end.
            # Clamping a stale link to the last page is the admin changelist's
            # UI rule (page_window(clamp=True)), not an API's.
            page_num = bounded_int(
                request.GET.get("page", "1"), name="page", lo=1, hi=max_offset()
            )
            paginator = Paginator(qs, per_page=self.per_page)
            page = await paginator.page(page_num)
            items = page.items
            context = self.get_context_data(
                page=page,
                paginator=paginator,
                **kwargs,
            )
        else:
            # per_page = 0: the whole listing in one read, refused by name once
            # it outgrows the platform ceiling rather than cut short.
            items = await qs.all_within(max_limit(), what=f"{type(self).__name__}.get")
            context = self.get_context_data(**kwargs)

        # bounded: one page of rows when the view sets per_page, and at most
        # REQUEST_MAX_LIMIT rows (all_within refuses past it) where per_page = 0
        context[self.context_object_name] = [
            self.serialize_item(item) for item in items
        ]
        return Response.json(context)

    def apply_filters(self, qs, request):
        """Override to apply request-based filters to the queryset."""
        return qs

    def get_context_data(self, **kwargs):
        """Build the response context dict."""
        context = {}
        if "page" in kwargs:
            page = kwargs["page"]
            context["page"] = page.number
            context["num_pages"] = page.num_pages
            context["count"] = page.count
            context["has_next"] = page.has_next
            context["has_previous"] = page.has_previous
        return context

    def serialize_item(self, item) -> dict[str, object]:
        """Convert a model instance to a dict for JSON response."""
        if hasattr(item, "_meta"):
            # dynamic-attr: reading model-instance fields by runtime column names from its _meta
            return {col: getattr(item, col) for col in item._meta.column_names}
        if hasattr(item, "__dict__"):
            return {k: v for k, v in item.__dict__.items() if not k.startswith("_")}
        return {"value": item}


class DetailView(View):
    """Display a single model instance by primary key.

    Attributes:
        model: The Model class to query
        pk_url_kwarg: URL kwarg name for the PK (default: "id")
        context_object_name: Name for the object in context (default: "object")
    """

    model = None
    pk_url_kwarg: str = "id"
    context_object_name: str = "object"

    async def get_object(self, **kwargs):
        """Fetch the object by PK. Returns None if not found."""
        pk = require_path_param(type(self).__name__, kwargs, self.pk_url_kwarg)
        try:
            return await self.model.objects.get(**{self.model._meta.pk_field: pk})
        except self.model.DoesNotExist:
            return None

    async def get(self, request, **kwargs):
        """Handle GET: return single object."""
        obj = await self.get_object(**kwargs)
        if obj is None:
            return Response.error(404, "Not found")

        data = self.serialize_object(obj)
        return Response.json({self.context_object_name: data})


class CreateView(View):
    """Handle object creation via POST.

    Attributes:
        model: The Model class to create
        fields: List of field names to accept from request body
        success_url: URL to redirect to after creation (or return in JSON)
    """

    model = None
    fields: list[str] | None = None
    success_url: str | None = None

    async def get(self, request, **kwargs):
        """Handle GET: return form schema / field list."""
        field_list = self.get_fields()
        return Response.json({"fields": field_list})

    async def post(self, request, **kwargs):
        """Handle POST: create object from request body."""
        data = request.json or {}

        # Filter to allowed fields
        field_list = self.get_fields()
        # bounded: one entry per field the view declares — a body with a
        # thousand keys the model does not have produces none of them, and the
        # body itself never exceeds MAX_BODY_SIZE
        create_data = {k: v for k, v in data.items() if k in field_list}

        # Validate
        errors = self.validate(create_data)
        if errors:
            return Response.error(400, "Validation error", errors=errors)

        obj = await self.model.objects.create(**create_data)
        result = self.serialize_object(obj)

        response_data = {"created": result}
        if self.success_url:
            response_data["redirect"] = self.success_url
        return Response.json(response_data, status=201)

    def get_fields(self) -> list[str]:
        """Return the list of allowed fields."""
        if self.fields:
            return list(self.fields)
        if self.model:
            # Not writable_columns: a column declared editable=False (a
            # privilege flag, an ownership stamp) is never taken from a body.
            return list(self.model._meta.assignable_columns)
        return []

    def validate(self, data: dict[str, object]) -> dict[str, str]:
        """Override to add custom validation. Return dict of field → error message."""
        return {}


class UpdateView(View):
    """Handle object updates via PUT/PATCH.

    Attributes:
        model: The Model class to update
        fields: List of field names to accept
        pk_url_kwarg: URL kwarg name for the PK (default: "id")
        success_url: URL to redirect to after update
    """

    model = None
    fields: list[str] | None = None
    pk_url_kwarg: str = "id"
    success_url: str | None = None

    async def get_object(self, **kwargs):
        pk = require_path_param(type(self).__name__, kwargs, self.pk_url_kwarg)
        try:
            return await self.model.objects.get(**{self.model._meta.pk_field: pk})
        except self.model.DoesNotExist:
            return None

    async def get(self, request, **kwargs):
        """Handle GET: return current object data."""
        obj = await self.get_object(**kwargs)
        if obj is None:
            return Response.error(404, "Not found")
        data = self.serialize_object(obj)
        return Response.json({"object": data, "fields": self.get_fields()})

    async def put(self, request, **kwargs):
        """Handle PUT: full update."""
        return await self._do_update(request, **kwargs)

    async def patch(self, request, **kwargs):
        """Handle PATCH: partial update."""
        return await self._do_update(request, partial=True, **kwargs)

    async def _do_update(self, request, partial=False, **kwargs):
        obj = await self.get_object(**kwargs)
        if obj is None:
            return Response.error(404, "Not found")

        data = request.json or {}
        field_list = self.get_fields()
        # bounded: one entry per field the view declares, as on create
        update_data = {k: v for k, v in data.items() if k in field_list}

        errors = self.validate(update_data)
        if errors:
            return Response.error(400, "Validation error", errors=errors)

        # Apply updates
        for key, value in update_data.items():
            # dynamic-attr: assigning a model field named by request-supplied key (validated against get_fields)
            setattr(obj, key, value)
        await obj.save()

        result = self.serialize_object(obj)
        response_data = {"updated": result}
        if self.success_url:
            response_data["redirect"] = self.success_url
        return Response.json(response_data)

    def get_fields(self) -> list[str]:
        if self.fields:
            return list(self.fields)
        if self.model:
            # Not writable_columns: a column declared editable=False (a
            # privilege flag, an ownership stamp) is never taken from a body.
            return list(self.model._meta.assignable_columns)
        return []

    def validate(self, data: dict[str, object]) -> dict[str, str]:
        return {}


class DeleteView(View):
    """Handle object deletion via DELETE.

    Attributes:
        model: The Model class to delete from
        pk_url_kwarg: URL kwarg name for the PK (default: "id")
        success_url: URL to redirect to after deletion
    """

    model = None
    pk_url_kwarg: str = "id"
    success_url: str | None = None

    async def get_object(self, **kwargs):
        pk = require_path_param(type(self).__name__, kwargs, self.pk_url_kwarg)
        try:
            return await self.model.objects.get(**{self.model._meta.pk_field: pk})
        except self.model.DoesNotExist:
            return None

    async def get(self, request, **kwargs):
        """Handle GET: return confirmation data."""
        obj = await self.get_object(**kwargs)
        if obj is None:
            return Response.error(404, "Not found")
        data = self.serialize_object(obj)
        return Response.json({"object": data, "confirm": "DELETE to confirm"})

    async def delete(self, request, **kwargs):
        """Handle DELETE: delete object."""
        obj = await self.get_object(**kwargs)
        if obj is None:
            return Response.error(404, "Not found")

        pk_value = obj.pk
        await obj.delete()

        response_data = {"deleted": pk_value}
        if self.success_url:
            response_data["redirect"] = self.success_url
        return Response.json(response_data)


# ── Mixins ───────────────────────────────────────────────────────────────────
#
# Each of these wraps ``dispatch`` and then hands the request on to the
# implementation that follows it. A mixin cannot name that implementation — it
# is decided by the MRO of the view it was composed into, and two of these
# stacked on one view each hand on to a different one — so it is resolved at
# class creation instead, into a private slot per (mixin, method) pair. Reaching
# it through a zero-argument ``super()`` would load the method's ``__class__``
# closure cell on every request, and a closure cell is one object every thread
# in the process shares.
#
# The slot is what the mixin's own ``dispatch`` reads, and that body is only
# reached from a user's ``dispatch`` override or a direct call. A registration
# goes through the guard each class compiled for itself — see
# :func:`_compile_guard` — which reads no slot and no class at all.


class LoginRequiredMixin:
    """Mixin that requires authentication.

    Add before View in MRO:
        class MyView(LoginRequiredMixin, DetailView):
            ...

    Redirects unauthenticated users to LOGIN_URL from conf settings.
    Override login_url on the class to use a per-view URL instead.
    """

    login_url: str | None = None
    #: The ``dispatch`` that follows this mixin on a view's MRO.
    _login_required_base_dispatch: ClassVar[Callable[..., Awaitable[Response]]]
    #: This guard compiled for one class, or None when nothing follows it.
    _login_required_compiled_dispatch: ClassVar[
        Callable[..., Awaitable[Response]] | None
    ]

    def __init_subclass__(cls, **kwargs) -> None:
        super().__init_subclass__(**kwargs)
        _bind_base_dispatch(cls, LoginRequiredMixin, "_login_required_base_dispatch")
        compiled = _compile_guard(
            cls, "_login_required_base_dispatch", _LOGIN_GUARD_SOURCE, {}
        )
        cls._login_required_compiled_dispatch = compiled
        _enter_through(cls, LoginRequiredMixin, compiled)

    def _get_login_url(self) -> str:
        """Return the login URL — class attribute overrides conf setting."""
        if self.login_url is not None:
            return self.login_url
        return get_setting("LOGIN_URL")

    async def dispatch(self, request, **kwargs):
        """The guard as reached from a ``dispatch`` override or a direct call.

        A registration does not come through here: it calls the guard this
        class compiled for itself (:func:`_compile_guard`), which answers the
        same way without reading the view's class.
        """
        user = request.user
        if user is None:
            login_url = self._get_login_url()
            return Response.redirect(login_url, status=302)
        if not user.is_authenticated:
            login_url = self._get_login_url()
            return Response.redirect(login_url, status=302)
        return await type(self)._login_required_base_dispatch(self, request, **kwargs)


class PermissionRequiredMixin:
    """Mixin that requires specific permission(s).

    Add before View in MRO:
        class MyView(PermissionRequiredMixin, UpdateView):
            permission_required = "edit_user"
    """

    permission_required: str | list[str] = ""
    #: The ``dispatch`` that follows this mixin on a view's MRO.
    _permission_required_base_dispatch: ClassVar[Callable[..., Awaitable[Response]]]
    #: This guard compiled for one class, or None when nothing follows it or
    #: ``permission_required`` is not a string or a sequence of strings.
    _permission_required_compiled_dispatch: ClassVar[
        Callable[..., Awaitable[Response]] | None
    ]

    def __init_subclass__(cls, **kwargs) -> None:
        super().__init_subclass__(**kwargs)
        _bind_base_dispatch(
            cls, PermissionRequiredMixin, "_permission_required_base_dispatch"
        )
        perms = _resolve_permissions(cls.permission_required)
        compiled = (
            None
            if perms is None
            else _compile_guard(
                cls,
                "_permission_required_base_dispatch",
                _PERMISSION_GUARD_SOURCE,
                {"_perms": perms},
            )
        )
        cls._permission_required_compiled_dispatch = compiled
        _enter_through(cls, PermissionRequiredMixin, compiled)

    async def dispatch(self, request, **kwargs):
        """The guard as reached from a ``dispatch`` override or a direct call.

        A registration does not come through here unless its initkwargs set
        ``permission_required``; otherwise it calls the guard this class
        compiled for itself over the class's permissions as a tuple.
        """
        user = request.user
        if user is None:
            return Response.error(401, "Authentication required")

        perms = self.permission_required
        if isinstance(perms, str):
            perms = [perms] if perms else []

        for perm in perms:
            if not user.has_perm(perm):
                return Response.error(403, "Permission denied")

        return await type(self)._permission_required_base_dispatch(
            self, request, **kwargs
        )


#: Each guard mixin's own ``dispatch``, to the class attribute its compiled
#: counterpart is stored under. Read at class creation only, to chain a stacked
#: guard to the compiled inner guard rather than to the shared body.
_GUARD_COMPILED_SLOTS: frozendict[Callable[..., Awaitable[Response]], str] = frozendict(
    {
        LoginRequiredMixin.__dict__["dispatch"]: "_login_required_compiled_dispatch",
        PermissionRequiredMixin.__dict__[
            "dispatch"
        ]: "_permission_required_compiled_dispatch",
    }
)


def _enter_through(
    cls: type,
    owner: type,
    compiled: Callable[..., Awaitable[Response]] | None,
) -> None:
    """Record ``compiled`` as what a registration of ``cls`` hands requests to.

    Only when ``owner``'s guard is the ``dispatch`` the class actually runs —
    the outermost one. A class with its own ``dispatch`` override, or with the
    other guard in front, gets nothing from this guard: the override runs the
    mixins' own bodies through ``super()``, and the outer guard records itself.
    Always written, so a subclass never inherits an ancestor's entry — which
    ends in the ancestor's method table, not its own.
    """
    if cls.dispatch is owner.__dict__["dispatch"]:
        cls._guard_entry_dispatch = compiled
    elif "_guard_entry_dispatch" not in cls.__dict__:
        cls._guard_entry_dispatch = None


# The dispatch plan is reached through a slot descriptor once per field per
# request, and every one of those descriptors is found by walking this class's
# MRO. One plan exists per registered route, for the process.
pin_class(ViewDispatch)
