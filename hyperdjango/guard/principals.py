"""The principal types the guard knows how to evaluate.

Every requirement in a chain reads ``request.user`` and asks it the questions
the platform principal surface answers — ``is_authenticated``, ``in_group``,
``has_perm``, ``org_roles``. Those questions are answered by ``User``,
``SessionUser``, ``AnonymousUser`` and the organizations package's
``OrgPrincipal``, and by nothing else.

Handing the chain something else used to be indistinguishable from a denial.
A raw session dict, a bare model instance, a string — anything without the
surface — made every requirement fall to its "no" branch, and the caller got a
permanent 403 with no line anywhere saying why. That is a misconfiguration, not
a decision about this caller, and the two must not look the same: one is fixed
by editing the wiring, the other by granting a role. So the evaluator checks
the type once, at the top of the chain, and a type it does not know raises
:class:`~hyperdjango.guard.types.GuardConfigurationError` naming that type.

The set is a registry rather than a literal tuple because the types are not all
in one package: ``orgs`` owns ``OrgPrincipal`` and imports the guard, so the
guard cannot import it back. A package that defines its own principal declares
it here at import time, which is necessarily before any request can carry one.

Reads take the published tuple, not the registry, so the per-request check is
one attribute load and one ``isinstance``; ``register_principal_type`` republishes
the tuple under the registry's lock, the same publish-don't-mutate discipline
:class:`~hyperdjango.extensions.Registry` itself uses.

Usage:
    from hyperdjango.guard.principals import register_principal_type

    register_principal_type(OrgPrincipal, "an organization API-key principal")
"""

import threading

from hyperdjango.auth.user import AnonymousUser, SessionUser, User
from hyperdjango.extensions import Registry
from hyperdjango.guard.types import GuardConfigurationError
from hyperdjango.immortal import immortal

principal_types: Registry[type, str] = Registry(
    subject="principal type",
    call="register_principal_type",
)
principal_types.seed(
    {
        User: "the ORM user model",
        SessionUser: "a session-backed user",
        AnonymousUser: "no authenticated caller",
    }
)

# The projection the request path reads. Rebuilt on every registration and
# published whole, so a reader never sees a partial tuple. Pinned: every
# guarded request reads it by name in check_principal, and an ordinary tuple
# read by every server thread is a reference count they all contend for. A
# registration replaces it with another pinned tuple, so what is pinned is
# bounded by the number of principal types ever declared.
_known: tuple[type, ...] = immortal(tuple(principal_types.snapshot()))

# The same types as a set, for the exact-type test check_principal makes first.
# ``isinstance(user, _known)`` walks the tuple in order, and its first entry is
# ``User``, whose metaclass is not ``type``: the interpreter then looks up and
# binds ``__instancecheck__`` on it — a new bound method, and a reference on
# the class, per call — before it ever reaches ``SessionUser``, the type
# almost every request carries. Measured alone, that check read a quarter of
# the machine's control across twenty-four threads. A request's principal is
# nearly always exactly one of the declared types, so a set membership test on
# ``type(user)`` answers it without walking anything; ``isinstance`` stays
# behind it for a subclass. Published and pinned with the tuple.
_known_exact: frozenset[type] = immortal(frozenset(_known))
_publish_lock = threading.Lock()


def register_principal_type(cls: type, description: str) -> type:
    """Declare ``cls`` a principal the guard may evaluate.

    ``description`` is what the type means, in a few words; it appears in the
    error a misconfigured chain raises, which is the only place anyone reads
    it. Registering the same type twice with the same description is a no-op,
    as it is for every named authority in the platform.

    Returns:
        ``cls``, so this also reads as a decorator where one is wanted.
    """
    global _known, _known_exact
    principal_types.register(cls, description)
    with _publish_lock:
        published = tuple(principal_types.snapshot())
        # A repeated registration changes nothing and pins nothing new.
        if published != _known:
            # The set first: a reader that sees the new tuple may consult the
            # set only after, and must find the new type in it.
            _known_exact = immortal(frozenset(published))
            _known = immortal(published)
    return cls


def known_principal_types() -> tuple[type, ...]:
    """Every principal type the guard can evaluate, in registration order."""
    return _known


def check_principal(user: object) -> None:
    """Refuse a ``request.user`` the requirement chain cannot read.

    ``None`` is a caller the chain understands — nobody is signed in — so it
    passes. Anything else must be a registered principal type.

    Raises:
        GuardConfigurationError: ``user`` is of a type no requirement can
            question, which would otherwise deny every request silently.
    """
    if user is None or type(user) in _known_exact or isinstance(user, _known):
        return
    offered = type(user)
    known = ", ".join(f"{cls.__module__}.{cls.__qualname__}" for cls in _known)
    raise GuardConfigurationError(
        f"request.user is {offered.__module__}.{offered.__qualname__}, which "
        f"the guard cannot evaluate: it does not answer is_authenticated, "
        f"in_group or has_perm, so every requirement in the chain would deny "
        f"this request without saying why. Assign one of {known} — or declare "
        f"the type with hyperdjango.guard.principals.register_principal_type "
        f"if it implements the principal surface."
    )


__all__ = [
    "check_principal",
    "known_principal_types",
    "principal_types",
    "register_principal_type",
]
