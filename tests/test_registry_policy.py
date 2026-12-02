"""Validation gate: every registry the platform ships states one policy.

Nineteen registration mechanisms had four different duplicate-registration
policies between them and exactly one said in its docstring which it used, so
an author had to read each implementation to find out whether registering a
name already in use would raise, be ignored, or silently take the name over.
Taking it over is the answer that costs something: it replaced the built-in
``is_owner`` predicate process-wide, it evicted a template library and made
every filter on it unreachable by name, and it changed the HTTP status every
handler in the process answers for an exception type — each with no error and
no log line.

The platform now has one rule, written down in ``hyperdjango.extensions``:

  * A name → value map is a :class:`hyperdjango.extensions.Registry`. The same
    value under a bound name is a no-op, a different value raises, and
    ``replace=True`` is how a caller says it meant to take the name over.
  * Anything that is NOT that shape — an ordered pipeline, an observer list, a
    single slot, per-application state — says its own policy in its
    registration docstring, in one sentence beginning "Duplicate policy:".

This gate holds every mechanism to one or the other, by importing the module
and looking at the live object rather than at source text, so a registry that
is quietly reverted to a plain dict fails here rather than at the incident.

The ``Registry`` half also pins the locking rule from the same module: a
registry mutable after import time carries a lock. The primitive always does,
which is the point of migrating onto it.
"""

import inspect
import threading
from collections.abc import Callable
from dataclasses import dataclass

import hyperdjango.app
import hyperdjango.auth.oauth2
import hyperdjango.auth.permissions
import hyperdjango.auth.sessions
import hyperdjango.cache_adapters
import hyperdjango.commands
import hyperdjango.conf
import hyperdjango.doctor._registry
import hyperdjango.exceptions
import hyperdjango.fields
import hyperdjango.guard.requirements
import hyperdjango.jobs.assets
import hyperdjango.jobs.dags
import hyperdjango.jobs.registry
import hyperdjango.lookups
import hyperdjango.orgs.delivery
import hyperdjango.orgs.plans
import hyperdjango.orgs.roles
import hyperdjango.query_cache
import hyperdjango.signals
import hyperdjango.standalone_middleware
import hyperdjango.storage
import hyperdjango.tasks
import hyperdjango.telemetry.metrics
import hyperdjango.templating
import hyperdjango.timeline
import hyperdjango.versioning
from hyperdjango.extensions import Registry

# The sentence a mechanism that cannot be a Registry must carry. One phrase, so
# a reader grepping for it finds every policy statement in the platform at once.
POLICY_SENTENCE = "Duplicate policy:"

_LOCK_TYPE = type(threading.Lock())


@dataclass(frozen=True, slots=True)
class RegistryPoint:
    """One named authority that must be the shared primitive.

    ``module`` and ``attribute`` name the live object; ``why`` is what a reader
    needs to know about it when this gate fails.
    """

    module: object
    attribute: str
    why: str


@dataclass(frozen=True, slots=True)
class InstanceRegistryPoint:
    """One named authority that lives on an instance rather than a module.

    A process holds one of these per application rather than one per process,
    but a name in it is still resolved and then obeyed, so it answers the same
    duplicate policy. ``factory`` builds an empty one — the gate looks at the
    live attribute on a fresh instance, so a table quietly reverted to a plain
    dict fails here.
    """

    factory: Callable[[], object]
    attribute: str
    why: str


@dataclass(frozen=True, slots=True)
class DocumentedPoint:
    """One registration mechanism that is not a name → value map.

    ``owner`` is the module or class holding it, ``attribute`` the function or
    method whose docstring must carry :data:`POLICY_SENTENCE`, and ``shape``
    says why it cannot be a :class:`Registry`.
    """

    owner: object
    attribute: str
    shape: str


# Every process-global name → value map the platform looks a name up in and
# then obeys. Each one could previously be taken over silently.
REGISTRY_POINTS: tuple[RegistryPoint, ...] = (
    RegistryPoint(
        hyperdjango.auth.permissions,
        "_RULE_EVALUATORS",
        "an RBAC rule type decides whether a caller may act on a row",
    ),
    RegistryPoint(
        hyperdjango.exceptions,
        "_EXC_STATUS",
        "an exception type's HTTP status is what every client is told",
    ),
    RegistryPoint(
        hyperdjango.lookups,
        "_lookup_registry",
        "a lookup name compiles into a SQL predicate",
    ),
    RegistryPoint(
        hyperdjango.lookups,
        "_transform_registry",
        "a transform name rewrites the column a filter compares",
    ),
    RegistryPoint(
        hyperdjango.cache_adapters,
        "_adapter_registry",
        "an adapter name selects the cache backend a caller gets",
    ),
    RegistryPoint(
        hyperdjango.fields,
        "_field_registry",
        "a Python type's custom field decides what every model annotated with "
        "it stores",
    ),
    RegistryPoint(
        hyperdjango.templating,
        "_library_registry",
        "a library name carries every filter and tag registered on it",
    ),
    RegistryPoint(
        hyperdjango.commands,
        "_command_registry",
        "a command name is what the CLI dispatches",
    ),
    RegistryPoint(
        hyperdjango.doctor._registry,
        "_registry",
        "a doctor check's qualified name is what an operator reads in the "
        "report when deciding whether to ship",
    ),
    RegistryPoint(
        hyperdjango.auth.sessions,
        "_SESSION_ENRICHERS",
        "a session enricher writes the authorization state every request in "
        "that session is then trusted against, and a login walks the registry "
        "while an installer may still be adding to it",
    ),
    RegistryPoint(
        hyperdjango.telemetry.metrics,
        "_samplers",
        "a telemetry sampler is keyed by the callable itself, and the drain "
        "thread walks the registry while installers are still adding to it",
    ),
    RegistryPoint(
        hyperdjango.orgs.roles,
        "_CATALOG",
        "an organization role's rank decides who may confer it, so rebinding a "
        "role name silently changes who may grant it in every organization",
    ),
    RegistryPoint(
        hyperdjango.storage,
        "_storage_backends",
        "a backend name is what DEFAULT_FILE_STORAGE selects, so rebinding it "
        "silently moves every file the application stores",
    ),
    RegistryPoint(
        hyperdjango.orgs.delivery,
        "_DELIVERIES",
        "an invitation delivery carries the one copy of a bearer credential, so "
        "rebinding its name silently sends every invitation somewhere else",
    ),
)


# Name → value maps an application holds one of, rather than the process. Same
# policy: a name in them is resolved and then obeyed.
INSTANCE_REGISTRY_POINTS: tuple[InstanceRegistryPoint, ...] = (
    InstanceRegistryPoint(
        hyperdjango.orgs.plans.PlanRegistry,
        "_plans",
        "a plan name is what a live Subscription row holds, so rebinding it "
        "changes what every organization on that plan is entitled to",
    ),
    # The job engine's declarations. Each is re-registered from a worker
    # thread by ``--reload`` and dropped by ``forget_module``, after import.
    InstanceRegistryPoint(
        hyperdjango.jobs.registry.JobRegistry,
        "_jobs",
        "a job name or path is what a queued row's job_name resolves to, so "
        "rebinding it runs another class for every row",
    ),
    InstanceRegistryPoint(
        hyperdjango.jobs.registry.JobRegistry,
        "_declared",
        "a job class's declared name is the job_name every row it enqueues carries",
    ),
    InstanceRegistryPoint(
        hyperdjango.jobs.dags.DagRegistry,
        "_dags",
        "a DAG name is what a run row names, so rebinding it runs another graph",
    ),
    InstanceRegistryPoint(
        hyperdjango.jobs.assets.AssetRegistry,
        "_assets",
        "an asset key is what materializations and freshness deadlines name",
    ),
    InstanceRegistryPoint(
        hyperdjango.jobs.assets.AssetRegistry,
        "_checks",
        "an asset check's name is what its recorded results name",
    ),
)


# Mechanisms that are a different shape and therefore state their own policy.
DOCUMENTED_POINTS: tuple[DocumentedPoint, ...] = (
    DocumentedPoint(
        hyperdjango.guard.requirements.Require,
        "register",
        "a class attribute surface, not a dict",
    ),
    DocumentedPoint(
        hyperdjango.standalone_middleware.MiddlewareStack,
        "add",
        "an ordered pipeline",
    ),
    DocumentedPoint(hyperdjango.app.HyperApp, "use", "an ordered pipeline"),
    DocumentedPoint(
        hyperdjango.app.HyperApp, "on_startup", "an ordered list of lifecycle hooks"
    ),
    DocumentedPoint(
        hyperdjango.app.HyperApp, "on_shutdown", "an ordered list of lifecycle hooks"
    ),
    DocumentedPoint(
        hyperdjango.app.HyperApp, "add_health_check", "per-application, keyed by name"
    ),
    DocumentedPoint(
        hyperdjango.app.HyperApp,
        "exception_handler",
        "per-application, keyed by exception class",
    ),
    DocumentedPoint(
        hyperdjango.app.HyperApp,
        "add_exception_handler",
        "per-application, keyed by exception class",
    ),
    DocumentedPoint(hyperdjango.signals.Signal, "connect", "an observer list"),
    DocumentedPoint(
        hyperdjango.conf, "register_settings_changed_hook", "an observer list"
    ),
    DocumentedPoint(
        hyperdjango.conf,
        "register_setting",
        "the settings table every tier reads, a plain dict shared with the "
        "platform's own declarations",
    ),
    DocumentedPoint(
        hyperdjango.auth.permissions,
        "register_session_invalidation_hook",
        "an observer list",
    ),
    DocumentedPoint(
        hyperdjango.versioning.AppVersion,
        "register_component",
        "per-instance, keyed by name",
    ),
    DocumentedPoint(
        hyperdjango.timeline.EscalationEngine,
        "add_rule",
        "per-engine, an ordered list per entity type",
    ),
    DocumentedPoint(
        hyperdjango.auth.oauth2.OAuth2, "add_provider", "per-instance, keyed by name"
    ),
    DocumentedPoint(
        hyperdjango.query_cache.DependencyTracker,
        "register_dependency",
        "an accumulating relation — one target table, a set of dependents",
    ),
    DocumentedPoint(
        hyperdjango.query_cache.QueryCacheManager,
        "register_model",
        "binds no name; it feeds the accumulating dependency relation",
    ),
    DocumentedPoint(
        hyperdjango.tasks, "task", "binds no name; it wraps and returns a callable"
    ),
)


def _named(owner: object) -> str:
    """How an owner module or class reads in a failure message."""
    if inspect.ismodule(owner):
        return owner.__name__
    return f"{owner.__module__}.{owner.__qualname__}"


def test_named_authorities_are_the_shared_primitive():
    """Each process-global name → value map is a ``Registry``, not a dict."""
    wrong: list[str] = []
    for point in REGISTRY_POINTS:
        # dynamic-attr: this gate's whole job is to look up module and class
        # members named by a data table; the names are the test's input.
        value = getattr(point.module, point.attribute, None)
        if not isinstance(value, Registry):
            wrong.append(
                f"{_named(point.module)}.{point.attribute} is "
                f"{type(value).__name__}, not a Registry — {point.why}, so a "
                f"second registration under a bound name must raise rather "
                f"than take it over"
            )
    assert not wrong, "\n".join(wrong)


def test_per_application_authorities_are_the_shared_primitive():
    """A per-instance name → value map answers the same policy."""
    wrong: list[str] = []
    for point in INSTANCE_REGISTRY_POINTS:
        owner = point.factory()
        # dynamic-attr: as above — the attribute name is the table's input.
        value = getattr(owner, point.attribute, None)
        if not isinstance(value, Registry):
            wrong.append(
                f"{_named(point.factory)}.{point.attribute} is "
                f"{type(value).__name__}, not a Registry — {point.why}, so a "
                f"second registration under a bound name must raise rather "
                f"than take it over"
            )
    assert not wrong, "\n".join(wrong)


def test_named_authorities_carry_a_lock():
    """The locking rule: mutable after import time means it takes a lock."""
    unlocked: list[str] = []
    for point in REGISTRY_POINTS:
        # dynamic-attr: see above.
        value = getattr(point.module, point.attribute, None)
        if isinstance(value, Registry) and not isinstance(value._lock, _LOCK_TYPE):
            unlocked.append(f"{_named(point.module)}.{point.attribute}")
    assert not unlocked, (
        "registries mutable after import time must hold a lock: " + ", ".join(unlocked)
    )


def test_registry_register_states_its_policy():
    """The primitive's own ``register`` carries the sentence it stands for."""
    doc = inspect.getdoc(Registry.register) or ""
    assert POLICY_SENTENCE in doc, (
        "Registry.register is the one policy every named authority inherits; "
        f"its docstring must state it with '{POLICY_SENTENCE}'"
    )


def test_other_mechanisms_state_their_policy():
    """A mechanism that cannot be a ``Registry`` says what it does instead."""
    silent: list[str] = []
    for point in DOCUMENTED_POINTS:
        # dynamic-attr: see above.
        member = getattr(point.owner, point.attribute, None)
        if member is None:
            silent.append(
                f"{_named(point.owner)}.{point.attribute} no longer exists — "
                f"update this gate or restore the mechanism"
            )
            continue
        doc = inspect.getdoc(member) or ""
        if POLICY_SENTENCE not in doc:
            silent.append(
                f"{_named(point.owner)}.{point.attribute} is {point.shape}, so it "
                f"cannot be a Registry and must say its own policy in one "
                f"sentence beginning '{POLICY_SENTENCE}'"
            )
    assert not silent, "\n".join(silent)


def test_the_rule_is_written_down_once():
    """``hyperdjango.extensions`` states both rules this gate enforces."""
    import hyperdjango.extensions

    doc = hyperdjango.extensions.__doc__ or ""
    assert POLICY_SENTENCE in doc, (
        "the sentence other mechanisms must carry has to be named in the "
        "module that owns the rule, or a reader cannot find out what to write"
    )
    assert "lock" in doc.lower(), (
        "the locking rule — mutable after import time takes a lock — belongs "
        "in extensions.py's docstring beside the duplicate policy"
    )


def test_a_declaration_registry_replaces_a_redeclaration_and_refuses_a_stranger():
    """``origin``: the same declaration site re-run (a reload) replaces the
    bound value; another site is refused with the registry's own error type,
    naming both; ``forget_origin`` drops what a module declared."""

    class Refused(ValueError):
        pass

    @dataclass(frozen=True, slots=True)
    class Declared:
        origin: str
        version: int

    registry: Registry[str, Declared] = Registry(
        subject="thing",
        call="@thing",
        origin=lambda value: value.origin,
        refusal=Refused,
    )
    first = Declared("pkg.mod.fn", 1)
    registry.register("a", first)
    reloaded = Declared("pkg.mod.fn", 2)
    registry.register("a", reloaded)
    assert registry.get("a") is reloaded
    try:
        registry.register("a", Declared("other.fn", 1))
    except Refused as refused:
        assert "pkg.mod.fn" in str(refused) and "other.fn" in str(refused)
    else:
        raise AssertionError("a declaration from another origin was accepted")
    assert registry.get("a") is reloaded
    registry.register("b", Declared("pkg.other.fn", 1))
    registry.register("c", Declared("pkgx.fn", 1))
    assert registry.forget_origin("pkg") == 2
    assert registry.names() == ["c"]
