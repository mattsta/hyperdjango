"""A mixin resolves its base ONCE, at class creation, instead of per call.

A zero-argument ``super()`` inside a method body compiles to a ``__class__``
free variable. Every call to that method loads the closure cell holding it, and
a closure cell is one object every thread in the process shares: on
free-threaded 3.14 the load is a contended reference count, so twenty-four
threads running the method do not run it twenty-four times faster. Measured on
this platform, a per-request method that reached its base through ``super()``
read four per cent of the machine's control at twenty-four threads, and the
identical method with the base named explicitly read the control. There is no
way to pin a cell.

A method on a CONCRETE class can simply name its base — ``dict.get(self, key)``
rather than ``super().get(key)``. A method on a MIXIN cannot: which
implementation follows the mixin depends on the MRO of whatever class it was
composed into, and two applications compose it differently. Naming one base
statically would skip whatever a third mixin put between them, which is a
silent behaviour change rather than a slow one.

So the successor is resolved where the MRO is already final and nothing is on a
request path: class creation. :func:`bind_mro_successor` finds the
implementation ``super()`` would have found for one concrete class and stores it
on that class under a private name; the method then calls
``type(self)._slot(self, ...)``. It is the same function object, reached by one
attribute lookup on the concrete class the instance already carries, and MRO
order is preserved exactly — including the case where the successor is itself a
mixin method that goes on to reach ITS successor.

Every subclass re-binds on itself, so ``type(self)`` always finds the entry that
belongs to the instance's own class rather than an ancestor's.

That still leaves one shared piece: the mixin's method BODY is one code object
for every class it is composed into, and ``type(self)._slot`` in it reads a
different class for every composition. The interpreter specialises that load
against the class it last saw and deoptimises on the next, so a thread that
touches several composed classes in turn — a request that queries several
soft-deleted or tenant-scoped models — keeps running the generic load, which
on the free-threaded build locks the class it reads. Four compositions of the
same two queryset mixins, called round-robin, measured a quarter to a third of
the machine's control at twenty-four threads while one composition alone
measured the control.

:func:`compile_hooks_per_class` removes that last piece for the mixins that
register their hooks with :func:`register_per_class_hooks`: each composed class
gets its OWN copy of each hook, compiled from the mixin's fixed source text
into a small pinned namespace in which the successor is a global name. No load
in it reads the class, and each copy only ever sees its own class, so every
load specialises and stays specialised. The mixin's own bodies stay exactly as
they were for everything that reaches them another way — a subclass override
calling ``super()``, or the mixin class used on its own.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from types import FunctionType

from hyperdjango.immortal import immortal, immortalize_values

__all__ = [
    "PerClassHooks",
    "bind_mro_successor",
    "bind_mro_successors",
    "compile_hooks_per_class",
    "is_compiled_hook",
    "register_per_class_hooks",
    "successor_slot",
]

#: Marker key placed in every namespace a per-class hook is compiled into. It
#: is what tells one of these small generated tables — pinned whole — from a
#: module's own globals.
HOOK_NAMESPACE_MARKER = "__hyper_mixin_hook_ns__"

#: The global name a hook's source text calls its successor by.
SUCCESSOR_NAME = "_next"


def bind_mro_successor(cls: type, owner: type, method: str, slot: str) -> None:
    """Store on ``cls`` the ``method`` that follows ``owner`` in its MRO.

    Call this from ``owner.__init_subclass__``, once per subclass.

    Args:
        cls: The class being created — the concrete class whose MRO decides.
        owner: The mixin whose method wants its base. The search starts after
            this class in ``cls.__mro__``, which is exactly where a
            zero-argument ``super()`` in one of ``owner``'s methods starts.
        method: The name of the method being resolved, e.g. ``"save"``.
        slot: The private class attribute the implementation is stored under.
            One per (owner, method) pair, because two mixins in one MRO each
            resolve a different successor of the same method name and must not
            overwrite each other.

    Nothing is stored when the MRO has no implementation after ``owner`` — that
    composition has no base to reach, and a call would have raised on the
    ``super()`` attribute lookup too. It is left to raise at the call, where the
    message names the instance, rather than at class creation, where a mixin
    stacked on a mixin would be refused for a combination that is never used.
    """
    mro = cls.__mro__
    try:
        start = mro.index(owner) + 1
    except ValueError:
        # `owner` is not on this MRO: a subclass of a subclass that no longer
        # composes it cannot be reached by its methods either.
        return
    for base in mro[start:]:
        implementation = base.__dict__.get(method)
        # A copy compiled for another composed class is that class's view of
        # its own MRO; the mixin body it was compiled from sits further along
        # this MRO and is found there instead.
        if implementation is not None and implementation not in _COMPILED_HOOKS:
            # dynamic-attr: the attribute name is this call's argument — one
            # helper serves every (mixin, method) pair, so the name cannot be
            # written literally here.
            setattr(cls, slot, implementation)
            return


def successor_slot(owner: type, method: str) -> str:
    """The class attribute ``owner``'s successor of ``method`` is stored under.

    ``_SoftDeleteQuerySet_next_build_where_tree`` for ``_build_where_tree``,
    ``_SoftDeleteQuerySet_next_init`` for ``__init__``. The owner's name is in
    it because two mixins on one MRO each resolve a different successor of the
    same method; one leading underscore, so a method body can spell it
    literally without name mangling rewriting it.
    """
    return "_" + owner.__name__ + "_next_" + method.strip("_")


def bind_mro_successors(cls: type, owner: type, methods: tuple[str, ...]) -> None:
    """:func:`bind_mro_successor` for each of ``methods``, under :func:`successor_slot`.

    For a mixin with several hooks that each reach their base — a queryset
    mixin's ``__init__``, ``_clone`` and per-query hooks. Call it from the
    mixin's ``__init_subclass__`` AND once on the mixin class itself, which is
    used directly as a manager's class when a model lists only that mixin and
    whose own successors ``__init_subclass__`` never sees.
    """
    for method in methods:
        bind_mro_successor(cls, owner, method, successor_slot(owner, method))


# ── Hooks compiled per composed class ────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class PerClassHooks:
    """What a mixin hands :func:`compile_hooks_per_class` for its hooks.

    Attributes:
        owner: The mixin class whose methods these are.
        sources: Per hook name, fixed source text defining a function of that
            name — the same body as the mixin's method, with the successor
            called as ``_next`` and every other name a global. Nothing is
            interpolated into it; what varies between two compositions is the
            values bound in the namespace.
        namespace: The globals the bodies read — module constants, helper
            functions, classes. Every one lives for the process.
        peers: Global name -> hook name, for a body that calls another hook of
            the same class (the tenant hooks call ``_tenant_scope``). The global
            is bound to whatever that class resolves the hook to, a compiled
            copy or an override, so the call reads no attribute either.
    """

    owner: type
    sources: dict[str, str]
    namespace: dict[str, object]
    peers: dict[str, str]


#: The mixins that compile their hooks per class, by class. Written at import
#: when each mixin module registers; read at class creation only.
_PER_CLASS_HOOKS: dict[type, PerClassHooks] = immortal({})

#: Every function :func:`compile_hooks_per_class` produced. Read at class
#: creation only, to tell a compiled copy from a method a class body wrote.
_COMPILED_HOOKS: set[Callable[..., object]] = immortal(set())


def register_per_class_hooks(hooks: PerClassHooks) -> None:
    """Register ``hooks.owner``'s hook sources. Once per mixin, at import."""
    for name, source in hooks.sources.items():
        if name not in hooks.owner.__dict__:
            raise ValueError(
                f"{hooks.owner.__name__} has no method {name!r} to compile per class"
            )
        if f"def {name}(" not in source:
            raise ValueError(f"the source for {name!r} does not define {name!r}")
    immortalize_values(hooks.namespace)
    _PER_CLASS_HOOKS[hooks.owner] = hooks


def is_compiled_hook(fn: Callable[..., object]) -> bool:
    """Whether ``fn`` is a hook :func:`compile_hooks_per_class` compiled."""
    return fn in _COMPILED_HOOKS


def _names(source: str, name: str) -> bool:
    """Whether ``source`` uses the identifier ``name`` (not as part of another)."""
    return (
        re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", source)
        is not None
    )


def _definitions(cls: type, hook: str) -> list[tuple[type, Callable[..., object]]]:
    """Each class on ``cls``'s MRO that defines ``hook``, with its definition.

    Compiled copies are passed over: each one is another class's copy of a
    mixin body that sits further along this MRO and is found there.
    """
    found: list[tuple[type, Callable[..., object]]] = []
    for klass in cls.__mro__:
        implementation = klass.__dict__.get(hook)
        if implementation is not None and implementation not in _COMPILED_HOOKS:
            found.append((klass, implementation))
    return found


@dataclass(slots=True)
class _Compiler:
    """One class's compilation: what each hook resolves to on that class."""

    cls: type
    resolved: dict[tuple[str, int], Callable[..., object]]

    def resolve(self, hook: str) -> Callable[..., object] | None:
        """What ``cls`` runs for ``hook``: a compiled copy, or a definition."""
        return self._at(hook, _definitions(self.cls, hook), 0)

    def _at(
        self,
        hook: str,
        definitions: list[tuple[type, Callable[..., object]]],
        index: int,
    ) -> Callable[..., object] | None:
        if index >= len(definitions):
            return None
        key = (hook, index)
        done = self.resolved.get(key)
        if done is not None:
            return done
        klass, implementation = definitions[index]
        hooks = _PER_CLASS_HOOKS.get(klass)
        if hooks is None or hook not in hooks.sources:
            # Not a registered mixin body — QuerySet's own, a single-table
            # layer, an application's override: called as it is.
            self.resolved[key] = implementation
            return implementation
        source = hooks.sources[hook]
        namespace: dict[str, object] = {
            HOOK_NAMESPACE_MARKER: True,
            "__name__": hooks.owner.__module__,
        }
        namespace.update(hooks.namespace)
        if _names(source, SUCCESSOR_NAME):
            successor = self._at(hook, definitions, index + 1)
            if successor is None:
                # Nothing follows the mixin on this MRO: the mixin's own body
                # raises at the call, naming the instance, exactly as before.
                self.resolved[key] = implementation
                return implementation
            namespace[SUCCESSOR_NAME] = successor
        for global_name, peer in hooks.peers.items():
            if not _names(source, global_name):
                continue
            target = self.resolve(peer)
            if target is None:
                self.resolved[key] = implementation
                return implementation
            namespace[global_name] = target
        exec(source, namespace)  # noqa: S102 — fixed text, nothing interpolated
        compiled = namespace[hook]
        if not isinstance(compiled, FunctionType):
            raise TypeError(f"the source for {hook!r} did not define a function")
        # The qualified name is built here, at run time, so unlike a name a
        # class body declares it is an ordinary string — and every call of a
        # compiled ``async def`` hook builds a coroutine that takes a reference
        # on its function's qualified name and drops it when the coroutine
        # finishes. One string shared by every saving thread: measured on the
        # timestamp mixin's ``save``, the compiled hook held a model save at
        # 58 % of the machine's control while the identical body defined in a
        # module (whose name is an interned constant) read 142-161 %; pinning
        # nothing but this string moved the hook to 106-112 %. The function is
        # pinned below, so its name lives for the process either way.
        compiled.__qualname__ = immortal(f"{self.cls.__qualname__}.{hook}")
        compiled.__doc__ = implementation.__doc__
        _COMPILED_HOOKS.add(immortal(compiled))
        immortalize_values(namespace)
        immortal(namespace)
        self.resolved[key] = compiled
        return compiled


def compile_hooks_per_class(cls: type) -> None:
    """Give ``cls`` its own compiled copy of each registered mixin hook.

    Call it from each registered mixin's ``__init_subclass__``, after binding
    the slots. The first call on a class compiles the hooks of EVERY registered
    mixin on its MRO — the chain and the peers cross mixins, so one pass is
    what keeps a hook and the peer it calls the same copy — and the calls from
    the other mixins' hooks find the copies already in place.

    For each hook, ``cls`` gets a copy only when the first definition on its
    MRO is a registered mixin's body — an override anywhere before it (the
    class's own, or an ancestor's) is left to run as written, and reaches the
    mixins through ``super()`` and their slots as before. A registered mixin
    class itself gets nothing: its bodies are what an override's ``super()``
    reaches, and they must serve every composition.

    The copy for a hook hands on to the copy compiled for the next registered
    mixin on the same MRO, so a chain of mixins runs compiled to compiled, and
    to the plain definition of whatever comes after the last one.
    """
    if cls in _PER_CLASS_HOOKS:
        return
    hooks: list[str] = []
    for klass in cls.__mro__:
        registered = _PER_CLASS_HOOKS.get(klass)
        if registered is not None:
            hooks.extend(name for name in registered.sources if name not in hooks)
    compiler = _Compiler(cls, {})
    for hook in hooks:
        if hook in cls.__dict__:
            # The class's own method, or a copy an earlier call compiled.
            continue
        definitions = _definitions(cls, hook)
        if not definitions or definitions[0][0] not in _PER_CLASS_HOOKS:
            continue
        compiled = compiler.resolve(hook)
        if compiled is not None and compiled in _COMPILED_HOOKS:
            # dynamic-attr: the hook name comes from the registered mixins'
            # tables — one helper serves every mixin's hooks, so it cannot be
            # written literally.
            setattr(cls, hook, compiled)
