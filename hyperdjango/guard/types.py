"""
HyperGuard type definitions — frozen dataclasses for compiled permission specs.

All types are immutable (frozen dataclass). GuardSpec is the compiled output
of a requirement chain — built once at route registration, evaluated per-request.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from hyperdjango.enums import Enum
from hyperdjango.immortal import immortal, object_setattr, pin_class


class GuardConfigurationError(Exception):
    """The guard was wired in a way it cannot evaluate.

    Distinct from a denial: a denial is an answer about this caller, and this
    is a statement that the chain cannot produce an answer at all. It is raised
    at evaluation because that is the first moment the wiring is observable —
    the offending value arrives on the request, not at route registration — and
    it is a 500, not a 403, because no grant to any caller would change it.
    """


class RequirementKind(Enum):
    """Classification of guard requirements.

    PRECONDITION: Checks request state (authenticated, staff, rate limit).
                  No resource resolution needed. Fast, no DB queries.
    RESOURCE:     Resolves a named resource from path params + DB lookup,
                  then checks access (intent, ownership, membership).
    CUSTOM:       User-provided async callable for app-specific logic.
    """

    PRECONDITION = "precondition"
    RESOURCE = "resource"
    CUSTOM = "custom"


class DenyReason(Enum):
    """Standardized denial reasons for consistent error responses."""

    NOT_AUTHENTICATED = "not_authenticated"
    NOT_STAFF = "not_staff"
    RATE_LIMITED = "rate_limited"
    RESOURCE_NOT_FOUND = "resource_not_found"
    FORBIDDEN = "forbidden"
    CUSTOM = "custom"


_DENY_STATUS: frozendict[DenyReason, int] = frozendict(
    {
        DenyReason.NOT_AUTHENTICATED: 401,
        DenyReason.NOT_STAFF: 403,
        DenyReason.RATE_LIMITED: 429,
        DenyReason.RESOURCE_NOT_FOUND: 404,
        DenyReason.FORBIDDEN: 403,
        DenyReason.CUSTOM: 403,
    }
)


@dataclass(frozen=True, init=False)
class GuardDenial:
    """Result of a failed requirement evaluation.

    Constructor written out for the reason every frozen class near a request
    path has one: the generated one reaches ``object.__setattr__`` through a
    closure cell, once per field, and a shared cell does not parallelise.
    """

    reason: DenyReason
    message: str
    status_code: int = 0  # 0 = auto from reason
    retry_after: int | None = None  # seconds; emitted as Retry-After on 429

    def __init__(
        self,
        reason: DenyReason,
        message: str,
        status_code: int = 0,
        retry_after: int | None = None,
    ) -> None:
        """The signature ``@dataclass`` would have generated, written out."""
        object_setattr(self, "reason", reason)
        object_setattr(self, "message", message)
        object_setattr(self, "status_code", status_code)
        object_setattr(self, "retry_after", retry_after)

    @property
    def effective_status(self) -> int:
        if self.status_code:
            return self.status_code
        return _DENY_STATUS.get(self.reason, 403)


# Type alias for requirement evaluator functions.
# async (request, GuardContext) -> GuardDenial | None
EvaluateFn = Callable[..., Awaitable[GuardDenial | None]]


@dataclass(frozen=True, init=False)
class GuardRequirement:
    """Single requirement in a guard chain.

    Built by Require.* factory methods. Immutable after creation.
    The evaluator calls `evaluate_fn(request, context)` at runtime.

    Constructor written out: frozen, so the generated one read
    ``object.__setattr__`` out of a closure cell once per field.
    """

    kind: RequirementKind
    name: str  # Human-readable for logging/errors: "authenticated", "forum.write_post"
    evaluate_fn: EvaluateFn
    # For resource requirements: which key in GuardContext.resources to store the result
    resource_key: str | None = None

    def __init__(
        self,
        kind: RequirementKind,
        name: str,
        evaluate_fn: EvaluateFn,
        resource_key: str | None = None,
    ) -> None:
        """The signature ``@dataclass`` would have generated, written out."""
        object_setattr(self, "kind", kind)
        object_setattr(self, "name", name)
        object_setattr(self, "evaluate_fn", evaluate_fn)
        object_setattr(self, "resource_key", resource_key)


def _pin_requirement(requirement: GuardRequirement) -> GuardRequirement:
    """Pin one requirement of a route's chain, and what the evaluator reads off it.

    The evaluator reads ``evaluate_fn`` off every requirement on every request
    and calls it, and a denial reads ``name``: three objects a route's every
    thread shares. A requirement is part of a declaration and lives as long as
    the route that declared it, which is what makes pinning it legal.
    """
    immortal(requirement.evaluate_fn)
    immortal(requirement.name)
    return immortal(requirement)


@dataclass(frozen=True, init=False)
class GuardSpec:
    """Compiled guard specification for a route.

    Built once at decoration time from a sequence of Require.* calls.
    Evaluated per-request by the guard evaluator.

    **A spec is pinned when it is built**, with the tuple of its requirements
    and each requirement's evaluator and name. ``evaluate_guard`` reads
    ``spec.requirements`` and walks it on every request through the route, so
    an ordinary spec, tuple or requirement is a reference count every thread
    serving the route writes. A spec is a declaration — built by ``@guard``,
    ``@guard_action``, ``@guard_websocket`` or a caller composing one the way
    they do, and held by the route for the life of the process — so it is
    exactly what :mod:`hyperdjango.immortal` permits pinning; nothing builds
    one per request.
    """

    requirements: tuple[GuardRequirement, ...]
    route_name: str = ""  # For logging/startup validation

    def __init__(
        self,
        requirements: tuple[GuardRequirement, ...],
        route_name: str = "",
    ) -> None:
        """The signature ``@dataclass`` would have generated, written out,
        pinning what it stores (see the class docstring)."""
        pinned = immortal(tuple(_pin_requirement(r) for r in requirements))
        object_setattr(self, "requirements", pinned)
        object_setattr(self, "route_name", immortal(route_name))
        immortal(self)

    @property
    def requirement_names(self) -> tuple[str, ...]:
        return tuple(r.name for r in self.requirements)


# Sentinel for redirect URL storage in GuardContext.metadata
_REDIRECT_URL_KEY = "_guard_redirect_url"


@dataclass(init=False)
class GuardContext:
    """Mutable context accumulated during guard evaluation.

    Attached to request.guard after all requirements pass.
    Resource resolvers store their results here so downstream
    requirements and the handler can access resolved objects.

    One context is built per guarded request, and the generated constructor
    read three closure cells to do it — the has-default-factory sentinel plus a
    factory for each dict. Written out, it reads none.
    """

    resources: dict[str, object] = field(default_factory=dict)
    metadata: dict[str, object] = field(default_factory=dict)

    def __init__(
        self,
        resources: dict[str, object] | None = None,
        metadata: dict[str, object] | None = None,
    ) -> None:
        """The signature ``@dataclass`` would have generated, written out.

        ``None`` for either mapping means "not given" — the fresh empty dict
        the factory used to build.
        """
        self.resources = {} if resources is None else resources
        self.metadata = {} if metadata is None else metadata

    def __getattr__(self, name: str) -> object:
        # Allow request.guard.forum instead of request.guard.resources["forum"]
        resources = object.__getattribute__(self, "resources")
        if name in resources:
            return resources[name]
        msg = f"GuardContext has no resource '{name}'. Available: {', '.join(resources) or '(none)'}"
        raise AttributeError(msg)

    def __repr__(self) -> str:
        resource_keys = list(self.resources)
        return f"GuardContext(resources={resource_keys}, metadata_keys={list(self.metadata)})"


# GuardSpec and GuardRequirement are compiled once per guarded route and read on
# every request through it; GuardContext and GuardDenial are built per request —
# one context per guarded request, one denial per refusal. All four are pinned so
# neither the instances' type machinery nor the enums' members are reference
# counted on the request path.
for _guard_class in (
    RequirementKind,
    DenyReason,
    GuardDenial,
    GuardRequirement,
    GuardSpec,
    GuardContext,
):
    pin_class(_guard_class)

del _guard_class
