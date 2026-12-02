"""Registration-time checks and the shared primitive named authorities register into.

Two things live here, because both answer the same question — what must be true
at the moment an application hands the platform something it will consult later.

Callable kind
-------------
An extension point takes a callable the platform will call later — a rate-limit
key function, a metering account resolver, a task's completion hook, a telemetry
sampler. Each point calls its callable in exactly one way: some await it, some
do not. Passing the wrong kind is the single easiest mistake to make against
these APIs, and the failures are quiet in both directions.

A coroutine function handed to a site that does not await it returns a
coroutine object. That object is truthy, is not None, and is a perfectly good
dictionary key — so the value flows onward and is used as if it were an answer.
A rate limiter keyed that way gives every request its own bucket and stops
limiting; a meter attributes usage to a coroutine object; a completion hook
never runs and the ``try`` around it never fires, so the log says nothing. The
only trace is a "coroutine was never awaited" warning, in a stream nobody is
reading during an incident.

The reverse is louder but no better placed: a plain function handed to a site
that awaits it raises ``TypeError`` inside a request, long after the line that
caused it.

Both are decidable the moment the callable is handed over. These helpers do
that, and say what the site expects and what to change — so the error arrives
at the registration that is wrong, not at the request that trips over it.

Usage, at the point a callable is accepted::

    from hyperdjango.extensions import require_sync_callable

    def __post_init__(self) -> None:
        require_sync_callable(self.key_func, owner="RateLimitMiddleware", param="key_func")

Named authorities — the one duplicate-registration policy
---------------------------------------------------------
A *named authority* is a registry the platform looks a string or a type up in
and then obeys: a lookup, a transform, a cache adapter, a custom field, a
template library, a management command, an RBAC rule type, an exception's HTTP
status. They had four different duplicate policies between them and only one
said which it used, so an author had to read each implementation to learn
whether a second registration under a name already in use would raise, be
ignored, or silently take the name over. Taking it over is the dangerous
answer: ``register_rule_type("is_owner", ...)`` replaced object-ownership
checking process-wide, for every model, with no error and no log line.

:class:`Registry` is that one policy, and every named authority in the platform
is one::

    _RULE_EVALUATORS: Registry[str, RuleEvaluator] = Registry(
        subject="rule type", call="register_rule_type"
    )

    def register_rule_type(name, evaluator, *, replace=False):
        _RULE_EVALUATORS.register(name, evaluator, replace=replace)

Registering a name already bound to the SAME value is a no-op, so an idempotent
installer and a re-imported module cost nothing. Registering a DIFFERENT value
under a bound name raises, naming both sides — including when the bound value
is one of the platform's own built-ins, which is the case that matters, because
the built-in names are exactly the ones an author writing a variant reaches for.
``replace=True`` is how a caller says it meant to take the name over: then it is
deliberate, it is visible at the call site, and it is greppable.

A registry of *declarations* -- a job class, a ``@dag`` or ``@asset`` function
-- has one more case: a module re-run (``--reload``, a harness that writes a
module and imports it again) declares the same thing again as a NEW object. Such
a registry names each value's ``origin`` (where it was written,
``module.qualname``): a different value from the SAME origin is the
re-declaration and replaces the bound one; a value from another origin is
refused as ever, naming both origins. ``forget_origin(module)`` drops what a
module (and its submodules) declared.

A registry that is NOT a name → value map — an ordered pipeline such as the
middleware stack, or an observer list such as a signal's receivers — cannot use
this, and states its own policy in one sentence in its registration docstring
beginning "Duplicate policy:". ``tests/test_registry_policy.py`` holds every
registry the platform ships to one or the other.

Locking — when a registry needs one
------------------------------------
The rule: **a registry that can be mutated after import time takes a lock; one
populated only at import time, by decorators or module-level calls, need not —
and says so.** :class:`Registry` takes one, because a named authority is
reachable from an installer that runs while the server is already serving.

Mutation is copy-on-write: the read path takes no lock at all and loads one
attribute, so a concurrent registration can never be observed half-applied. It
is the shape ``Signal`` uses for its receiver list, for the same reason — under
free-threading an unguarded dict mutation racing a read can lose an entry or
corrupt the table outright, and the dispatch read happens on every request.

Per-application state — an app's exception handlers, health checks, lifecycle
hooks and middleware stack — is not a process registry: it is built once while
the application is being constructed, before anything serves, and each of those
methods says so.
"""

import inspect
import threading
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field

from hyperdjango.immortal_compat import immortal, pin_class

__all__ = [
    "REGISTRY_PIN_MAX",
    "Registry",
    "require_async_callable",
    "require_sync_callable",
]

#: Publications a ``pin=True`` registry pins before it stops pinning. Every
#: mutation of a registry publishes a WHOLE new table (that is what makes the
#: read lock-free), so a pinned registry pins one dictionary per mutation and
#: an immortal object is never freed. The ceiling is cumulative and is never
#: reset by a ``clear()``: a program registers its extensions while it imports,
#: which is tens of entries, and anything that mutates a registry hundreds of
#: times is a loop rather than a declaration. Past the ceiling the registry
#: keeps working exactly as before and its tables are simply ordinary objects.
REGISTRY_PIN_MAX: int = 256


def _describe(fn: Callable) -> str:
    """The clearest name available for a callable, for an error message.

    Every read here is reflection over a callable the APPLICATION wrote, not a
    platform type: it may be a function, a bound method or an instance of a
    class with ``__call__``, and those carry different subsets of these
    attributes. A lambda has ``__qualname__`` and no useful module; a callable
    instance has neither. There is no known type to read directly.
    """
    # dynamic-attr: an arbitrary user callable — see the docstring above.
    name = getattr(fn, "__qualname__", None) or getattr(fn, "__name__", None)
    if name:
        # dynamic-attr: same; many callable objects have no __module__ at all.
        module = getattr(fn, "__module__", "")
        return f"{module}.{name}" if module else name
    return repr(fn)


def _is_async(fn: Callable) -> bool:
    """Whether calling ``fn`` produces an awaitable.

    A callable object with an ``async def __call__`` answers True here and
    False to a bare ``inspect.iscoroutinefunction`` check, which is why this is
    not inlined at the call sites.
    """
    if inspect.iscoroutinefunction(fn):
        return True
    # dynamic-attr: asking whether an arbitrary user class implements __call__
    # at all. A plain function reaches the branch above; this one exists for
    # instances, where the attribute's presence is the question being asked.
    call = getattr(type(fn), "__call__", None)
    return call is not None and inspect.iscoroutinefunction(call)


def require_sync_callable(fn: Callable | None, *, owner: str, param: str) -> None:
    """Refuse a coroutine function where the caller will not await it.

    ``None`` is accepted: an optional extension point that was not supplied is
    not a mistake.

    Raises:
        TypeError: if ``fn`` would return a coroutine when called.
    """
    if fn is None or not _is_async(fn):
        return
    raise TypeError(
        f"{owner}({param}=...) calls its callable without awaiting it, and "
        f"{_describe(fn)} is a coroutine function. It would return a coroutine "
        f"object, which is not None and is truthy, so the value would be used "
        f"as if it were an answer and nothing would report an error. "
        f"Pass a plain function, or do the awaiting inside one."
    )


def require_async_callable(fn: Callable | None, *, owner: str, param: str) -> None:
    """Refuse a plain function where the caller will await it.

    ``None`` is accepted, as above.

    Raises:
        TypeError: if ``fn`` does not return an awaitable when called.
    """
    if fn is None or _is_async(fn):
        return
    raise TypeError(
        f"{owner}({param}=...) awaits its callable, and {_describe(fn)} is a "
        f"plain function. Awaiting its result raises TypeError inside a "
        f"request, far from this registration. Declare it with 'async def'."
    )


def _name_of(name: object) -> str:
    """How a registry key reads in an error message.

    Most keys are strings; ``register_field`` and ``register_exception_status``
    key by type, where the qualified class name is the useful thing to print
    and a bare repr of a string is not.
    """
    if isinstance(name, type):
        return f"{name.__module__}.{name.__qualname__}"
    return repr(name)


def _value_of(value: object) -> str:
    """How a registry value reads in an error message.

    Values are heterogeneous by construction — a registry holds whatever its
    subject is: a function, a ``Lookup`` instance, an adapter class, a
    ``(status, safe_detail)`` tuple. Callables get their qualified name because
    the repr of a function is an address nobody can act on; everything else
    reprs, which for the tuples and the instances is exactly right.
    """
    if callable(value):
        return _describe(value)
    return repr(value)


@dataclass(slots=True)
class Registry[K, V]:
    """A name → value map with ONE duplicate-registration policy.

    Registering a name already bound to the same value is a no-op; registering
    a different value under a bound name raises ``ValueError`` unless the
    caller passes ``replace=True``. See this module's docstring for why that is
    the policy and why every named authority in the platform shares it.

    Reads are lockless: ``register`` replaces the whole dict under the lock, so
    ``get`` and ``snapshot`` load one attribute and can never see a half-written
    table. ``snapshot`` hands back the live dict rather than a copy, which makes
    it free to call on a request path — the caller must not mutate it.

    Args:
        subject: What a name in this registry names, singular and lowercase —
            "lookup", "rule type", "cache adapter". It appears in the conflict
            message, which is the only place an author reads it.
        call: The public function or class a caller reaches for, for the same
            message: "register_lookup", "Library".
        pin: Whether this registry is read on a per-request path. A registry
            that is declares itself process-lifetime and gets pinned WHOLE —
            itself, each published table, and that table's keys and values —
            so a request-path read costs a load rather than a contended
            reference count on the free-threaded interpreter. See
            :meth:`_publish` and :data:`REGISTRY_PIN_MAX`.
        origin: For a registry of declarations, where a value was declared
            (``module.qualname``): a different value from the same origin is a
            re-declaration and replaces the bound one; see the module docstring.
        refusal: The ``ValueError`` subclass a refused rebinding raises, so a
            domain registry keeps the exception its callers catch.
    """

    subject: str
    call: str
    pin: bool = False
    origin: Callable[[V], str] | None = None
    refusal: type[ValueError] = ValueError
    _entries: dict[K, V] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _pins_left: int = REGISTRY_PIN_MAX

    def __post_init__(self) -> None:
        """Pin a request-path registry the moment it exists.

        A caller reaches the registry BY NAME — ``_lookup_registry.get(...)``
        — before it reaches anything inside it, and that read is a reference
        count on an object every thread shares. Pinning the table and leaving
        the object holding it ordinary moves the contention one word and
        measures the same.
        """
        if self.pin:
            immortal(self)
            self._publish(self._entries)

    def _publish(self, entries: dict[K, V]) -> None:
        """Install ``entries`` as the live table, pinning it when asked.

        Every mutation publishes a whole new dictionary rather than writing
        into the old one — that is what lets ``get`` and ``snapshot`` read
        without a lock — so a pinned registry pins each published table as it
        goes, together with its keys and its values. Pinning the dictionary
        alone would leave the read that MATTERS ordinary: a lookup compares
        the probe against a stored key and hands back a stored value, and both
        of those are counted unless they are pinned too.

        The count is bounded by :data:`REGISTRY_PIN_MAX` because an immortal
        object is never freed. Past the ceiling the registry publishes ordinary
        tables and behaves identically in every other respect.
        """
        if self.pin and self._pins_left > 0:
            self._pins_left -= 1
            immortal(entries)
            for name, value in entries.items():
                immortal(name)
                immortal(value)
        self._entries = entries

    def seed(self, entries: Mapping[K, V]) -> None:
        """Install the platform's own built-ins, at import time.

        Separate from ``register`` because these are not an extension: they are
        what the registry means before anyone extends it, and they are what a
        later conflicting registration is refused AGAINST. Seeding one name
        twice is a bug in the platform rather than in an application, so it
        raises with no ``replace`` escape.
        """
        with self._lock:
            merged = dict(self._entries)
            for name, value in entries.items():
                if name in merged:
                    raise ValueError(
                        f"{self.call}: built-in {self.subject} "
                        f"{_name_of(name)} is seeded twice."
                    )
                merged[name] = value
            self._publish(merged)

    def register(self, name: K, value: V, *, replace: bool = False) -> V:
        """Bind ``value`` to ``name``, refusing to shadow a different binding.

        Duplicate policy: the same value under the same name is a no-op, and a
        different value raises unless ``replace=True`` says the caller meant to
        take the name over -- or, in a registry that names an ``origin``, the
        different value was declared where the bound one was (a module re-run),
        which replaces it.

        Returns:
            ``value``, so this also reads as a decorator where one is wanted.

        Raises:
            ValueError: ``name`` is bound to a different value and ``replace``
                is False (the registry's ``refusal`` type).
        """
        with self._lock:
            existing = self._entries.get(name)
            if existing is not None and not replace:
                if existing is value or existing == value:
                    return value
                if self.origin is not None:
                    held, offered = self.origin(existing), self.origin(value)
                    if held != offered:
                        raise self.refusal(
                            f"{self.call}: the {self.subject} {_name_of(name)} "
                            f"is already {held}'s; {offered} cannot declare it "
                            f"too -- a name means one declaration."
                        )
                    self._publish({**self._entries, name: value})
                    return value
                raise self.refusal(
                    f"{self.call}: the {self.subject} name {_name_of(name)} is "
                    f"already bound to {_value_of(existing)}, and rebinding it "
                    f"to {_value_of(value)} would change what every existing "
                    f"user of that name means. Pick another name, or pass "
                    f"replace=True to take it over deliberately."
                )
            self._publish({**self._entries, name: value})
        return value

    def unregister(self, name: K) -> bool:
        """Drop ``name``. Returns whether it was bound."""
        with self._lock:
            if name not in self._entries:
                return False
            remaining = dict(self._entries)
            del remaining[name]
            self._publish(remaining)
        return True

    def forget(self, dropped: Callable[[K, V], bool]) -> int:
        """Drop every binding ``dropped(name, value)`` selects, in one
        publication; how many went."""
        with self._lock:
            kept = {k: v for k, v in self._entries.items() if not dropped(k, v)}
            gone = len(self._entries) - len(kept)
            if gone:
                self._publish(kept)
        return gone

    def forget_origin(self, module: str) -> int:
        """Drop every value declared in ``module`` or a module under it (its
        ``origin`` starts ``module.``) -- a harness that wrote a module and
        removed it again; how many went. Only a registry that names an
        ``origin``."""
        origin = self.origin
        if origin is None:
            raise TypeError(
                f"{self.call}: the {self.subject} registry names no origin, so "
                f"nothing in it was declared in a module"
            )
        prefix = module + "."
        return self.forget(lambda _name, value: origin(value).startswith(prefix))

    def get(self, name: K) -> V | None:
        """The value bound to ``name``, or None. Lockless."""
        return self._entries.get(name)

    def snapshot(self) -> dict[K, V]:
        """The live mapping, for a caller that iterates or does many lookups.

        Lockless and allocation-free: ``register`` never mutates the dict it
        published, it publishes a new one. The caller must treat the result as
        read-only — mutating it writes into the registry behind the policy.
        """
        return self._entries

    def names(self) -> list[K]:
        """Every bound name, in registration order."""
        return list(self._entries)

    def clear(self) -> None:
        """Drop every binding.

        For a caller that must start from a known registry state — a test that
        counts what discovery added, a process re-initialising a registry it
        owns entirely. Not a way around the duplicate policy: emptying the
        registry drops the built-ins too, which is visible immediately.
        """
        with self._lock:
            self._publish({})

    def __contains__(self, name: K) -> bool:
        return name in self._entries

    def __iter__(self) -> Iterator[K]:
        """Iterate the bound names, like a mapping."""
        return iter(self._entries)

    def __getitem__(self, name: K) -> V:
        """The value bound to ``name``, raising ``KeyError`` if it is not.

        Reading a registry like a mapping is fine; there is deliberately no
        ``__setitem__``, because writing one is the thing that has to go
        through the policy.
        """
        return self._entries[name]

    def __len__(self) -> int:
        return len(self._entries)


pin_class(Registry)
