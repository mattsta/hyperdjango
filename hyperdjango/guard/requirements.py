"""
HyperGuard requirement factories — Require.authenticated(), Require.resource(), etc.

Each factory returns a frozen GuardRequirement with an async evaluate_fn.
Requirements are composed into a guard chain via @guard(Require.a(), Require.b(), ...).
"""

import threading
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Any

from hyperdjango.auth.user import SessionUser, User
from hyperdjango.db.pgzig_connection import is_undefined_table
from hyperdjango.exceptions import require_path_param
from hyperdjango.guard.types import (
    _REDIRECT_URL_KEY,
    DenyReason,
    GuardContext,
    GuardDenial,
    GuardRequirement,
    RequirementKind,
)
from hyperdjango.immortal import immortal, object_setattr, pin_class
from hyperdjango.logging import logger
from hyperdjango.ratelimit import action_key, admit
from hyperdjango.timeline import get_timeline

_TIMELINE_CACHE_KEY = "_timeline_active_statuses"

# Tristate results for the timeline lookup. Distinguishing "no DB configured"
# (UNAVAILABLE) from "the DB errored" (ERROR) is a security requirement: a real
# DB error must FAIL CLOSED (deny) for ban/mute checks, while an absent timeline
# DB is a benign not-configured state that ban/mute allow through. Collapsing
# both to None (as the old code did) let a genuine DB error read as "unavailable
# → allow", so a banned user sailed past not_banned during a DB outage.
_TIMELINE_UNAVAILABLE = immortal(
    object()
)  # no database configured / table not provisioned
_TIMELINE_ERROR = immortal(object())  # real DB error / bug → callers must fail closed
_NOT_CACHED = immortal(
    object()
)  # sentinel distinguishing "absent" from a cached result

# Guards ``Require.register``'s read-modify-write. The requirement surface is a
# class rather than a dict, so it cannot be the shared Registry primitive, but
# it is mutated by installers that can run while the process is already serving
# — which is the platform's rule for when a registry takes a lock. Without it
# two installers racing can both read "unbound" and the second setattr wins
# silently, which is the exact outcome the refusal below exists to prevent.
_register_lock = threading.Lock()


def _timeline_table_missing(exc: BaseException) -> bool:
    """Whether a timeline query failed ONLY because its table isn't provisioned.

    A database that is reachable but has never had the timeline schema
    installed holds no status data at all — there is nothing a fail-closed
    denial would protect, so callers treat it exactly like "no database
    configured". Every OTHER exception stays a real error (fail closed).
    """
    return is_undefined_table(exc)


def _session_extra(user: object, key: str, default: object = None) -> object:
    """A session key the typed principal surface does not name, or ``default``.

    A few requirements read state only a session carries — the field-access map
    built at login, the ban and mute flags an application sets on its own
    session dict. ``SessionUser``, ``AnonymousUser`` and the organizations
    package's principal all expose ``get`` for exactly that. ``User`` does not:
    it is an ORM row, and a row is not a mapping, so ``user.get(...)`` on one
    raised ``AttributeError`` — a 500 out of a permission check, for a principal
    type the guard explicitly supports.

    A ``User`` carries no session state, so the key is absent by definition
    rather than missing by accident, and the default is the correct answer for
    it. The test is against ``User`` rather than for the presence of a ``get``
    method because the set of principal types is closed and declared in
    ``guard/principals.py``; a future one that cannot answer a session key
    belongs here, named, rather than behind a probe.
    """
    if isinstance(user, User):
        return default
    return user.get(key, default)


async def _get_cached_active_statuses(user_id: int, ctx: GuardContext):
    """Get active timeline statuses for a user, cached per guard chain.

    Returns one of:
      - ``set[str]`` — the active status strings (timeline answered),
      - ``_TIMELINE_UNAVAILABLE`` — no database configured or the timeline
        table isn't provisioned (benign),
      - ``_TIMELINE_ERROR`` — a genuine DB error/bug (callers fail closed).

    Caches in ctx.metadata so multiple guards in the same chain share ONE query.
    """
    cached = ctx.metadata.get(_TIMELINE_CACHE_KEY, _NOT_CACHED)
    if cached is not _NOT_CACHED:
        return cached

    try:
        tl = get_timeline()
        statuses = await tl.active_statuses("user", user_id)
        ctx.metadata[_TIMELINE_CACHE_KEY] = statuses
        return statuses
    except RuntimeError:
        # No database configured — unavailable (distinct from an error).
        ctx.metadata[_TIMELINE_CACHE_KEY] = _TIMELINE_UNAVAILABLE
        return _TIMELINE_UNAVAILABLE
    # A real DB error/bug is converted to the _TIMELINE_ERROR sentinel (distinct
    # from the RuntimeError "unavailable" case above), which makes every caller
    # fail CLOSED. Logged, not silently swallowed.
    # blind-except: security decision — DB error → ERROR sentinel, callers deny.
    except Exception as exc:
        if _timeline_table_missing(exc):
            # hyper_status_events not provisioned — the timeline holds no data
            # anywhere, so this is the SAME benign not-configured state as "no
            # database": nothing to fail closed over. A reachable DB whose
            # schema lacks the table (fresh install, tests) must not deny.
            ctx.metadata[_TIMELINE_CACHE_KEY] = _TIMELINE_UNAVAILABLE
            return _TIMELINE_UNAVAILABLE
        # Real DB error / programming bug — signal ERROR so callers fail closed.
        logger.error("[GUARD] Timeline lookup failed for user {uid}", uid=user_id)
        ctx.metadata[_TIMELINE_CACHE_KEY] = _TIMELINE_ERROR
        return _TIMELINE_ERROR


# ── Compiled built-in checks ─────────────────────────────────────────────────
#
# The requirements a route declares most — authenticated, staff, a group or
# role, a permission, superuser, a valid API key — decide from the request
# alone, and they used to be closures. A closure's cells are copied into its
# frame on EVERY call (the interpreter's COPY_FREE_VARS takes a reference on
# each), read or not, so ``Require.authenticated()``'s one cell was a reference
# count every thread serving the route wrote per request even on the allow
# path, and ``permission``/``group`` read their codename or group out of a cell
# on top. Pinning the function does not reach its cells.
#
# Each is now a frozen slotted record holding what it reads — its argument and
# every message it could answer with, decided at declaration — and an
# ``evaluate`` method the requirement carries as its ``evaluate_fn``. The
# record, the bound method and the requirement are pinned, and declarations
# are memoised on what they declare, so re-declaring ``Require.permission("x")``
# anywhere returns the one requirement already built and what is pinned is
# bounded by the program's declarations. Decisions, reasons, messages and
# names are unchanged. ``orgs/guard.py`` does the same for the organization
# checks.

_AUTH_REQUIRED = "Authentication required"


@dataclass(slots=True, frozen=True, init=False)
class _AuthenticatedCheck:
    """``Require.authenticated(redirect_url=...)``, compiled."""

    redirect_url: str | None

    def __init__(self, redirect_url: str | None) -> None:
        object_setattr(self, "redirect_url", immortal(redirect_url))

    async def evaluate(self, request: Any, ctx: GuardContext) -> GuardDenial | None:
        user = request.user
        if user is not None and user.is_authenticated:
            return None
        if self.redirect_url is not None:
            ctx.metadata[_REDIRECT_URL_KEY] = self.redirect_url
        return GuardDenial(DenyReason.NOT_AUTHENTICATED, _AUTH_REQUIRED)


@dataclass(slots=True, frozen=True, init=False)
class _StaffCheck:
    """``Require.staff()``, compiled. See :meth:`Require.staff`."""

    def __init__(self) -> None:
        pass

    async def evaluate(self, request: Any, ctx: GuardContext) -> GuardDenial | None:
        user = request.user
        if user is None or not user.is_authenticated:
            return GuardDenial(DenyReason.NOT_AUTHENTICATED, _AUTH_REQUIRED)

        if user.in_group("staff"):
            return None

        # Timeline fallback — only a real status set can GRANT staff.
        # UNAVAILABLE/ERROR simply don't grant (deny by default below).
        user_id = user.id
        if user_id is not None:
            statuses = await _get_cached_active_statuses(user_id, ctx)
            if isinstance(statuses, set) and "staff" in statuses:
                return None

        return GuardDenial(DenyReason.NOT_STAFF, "Staff access required")


@dataclass(slots=True, frozen=True, init=False)
class _GroupCheck:
    """``Require.group(name)`` / ``Require.role(name)``, compiled."""

    group_name: str
    lacks_group: str

    def __init__(self, group_name: str, lacks_group: str) -> None:
        object_setattr(self, "group_name", immortal(group_name))
        object_setattr(self, "lacks_group", immortal(lacks_group))

    async def evaluate(self, request: Any, ctx: GuardContext) -> GuardDenial | None:
        user = request.user
        if user is None or not user.is_authenticated:
            return GuardDenial(DenyReason.NOT_AUTHENTICATED, _AUTH_REQUIRED)
        if user.in_group(self.group_name):
            return None
        return GuardDenial(DenyReason.FORBIDDEN, self.lacks_group)


@dataclass(slots=True, frozen=True, init=False)
class _PermissionCheck:
    """``Require.permission(codename)``, compiled."""

    codename: str
    lacks_permission: str

    def __init__(self, codename: str, lacks_permission: str) -> None:
        object_setattr(self, "codename", immortal(codename))
        object_setattr(self, "lacks_permission", immortal(lacks_permission))

    async def evaluate(self, request: Any, ctx: GuardContext) -> GuardDenial | None:
        user = request.user
        if user is None or not user.is_authenticated:
            return GuardDenial(DenyReason.NOT_AUTHENTICATED, _AUTH_REQUIRED)
        if user.has_perm(self.codename):
            return None
        return GuardDenial(DenyReason.FORBIDDEN, self.lacks_permission)


@dataclass(slots=True, frozen=True, init=False)
class _SuperuserCheck:
    """``Require.superuser()``, compiled."""

    def __init__(self) -> None:
        pass

    async def evaluate(self, request: Any, ctx: GuardContext) -> GuardDenial | None:
        user = request.user
        if user is None or not user.is_authenticated:
            return GuardDenial(DenyReason.NOT_AUTHENTICATED, _AUTH_REQUIRED)
        if user.in_group("superuser"):
            return None
        return GuardDenial(DenyReason.FORBIDDEN, "Superuser access required")


@dataclass(slots=True, frozen=True, init=False)
class _APIKeyCheck:
    """``Require.api_key()``, compiled."""

    def __init__(self) -> None:
        pass

    async def evaluate(self, request: Any, ctx: GuardContext) -> GuardDenial | None:
        if request.api_key_valid:
            return None
        return GuardDenial(
            DenyReason.NOT_AUTHENTICATED,
            "Valid API key required",
            status_code=401,
        )


@dataclass(slots=True, frozen=True, init=False)
class _RateCheck:
    """``Require.rate(action, limit, window_seconds=)``, compiled."""

    action: str
    limit: int
    window: int

    def __init__(self, action: str, limit: int, window: int) -> None:
        object_setattr(self, "action", immortal(action))
        object_setattr(self, "limit", immortal(limit))
        object_setattr(self, "window", immortal(window))

    async def evaluate(self, request: Any, ctx: GuardContext) -> GuardDenial | None:
        admission = await admit(
            action_key(request, self.action), self.limit, self.window
        )
        if admission.allowed:
            return None
        return GuardDenial(
            DenyReason.RATE_LIMITED,
            f"Too many requests. Try again in {admission.reset}s.",
            retry_after=admission.reset,
        )


_CompiledCheck = (
    _AuthenticatedCheck
    | _StaffCheck
    | _GroupCheck
    | _PermissionCheck
    | _SuperuserCheck
    | _APIKeyCheck
    | _RateCheck
)

for _check_class in (
    _AuthenticatedCheck,
    _StaffCheck,
    _GroupCheck,
    _PermissionCheck,
    _SuperuserCheck,
    _APIKeyCheck,
    _RateCheck,
):
    pin_class(_check_class)

del _check_class

#: Every compiled built-in requirement, by what it declares: its factory's
#: name, its argument and its deny message. Written only while routes are
#: declared, under the lock; a request never reads it.
# not-request-path: read and written only by the Require.* built-in factories while a route is declared; a request reads the pinned requirement it returned, never this table.
_DECLARED: dict[tuple[str, str, str], GuardRequirement] = immortal({})
_declared_lock = threading.Lock()


def _declare(
    key: tuple[str, str, str], name: str, build: Callable[[], _CompiledCheck]
) -> GuardRequirement:
    """The pinned requirement for ``key``, compiled on its first declaration."""
    with _declared_lock:
        requirement = _DECLARED.get(key)
        if requirement is None:
            check = immortal(build())
            requirement = immortal(
                GuardRequirement(
                    kind=RequirementKind.PRECONDITION,
                    name=immortal(name),
                    evaluate_fn=immortal(check.evaluate),
                )
            )
            _DECLARED[immortal(key)] = requirement
    return requirement


class Require:
    """Factory for guard requirements.

    Usage:
        @guard(
            Require.authenticated(),
            Require.not_banned(),
            Require.resource("forum", resolver=resolve_forum, from_path="forum_name"),
            Require.check("karma", fn=check_karma),
        )
        async def my_route(request, forum_name: str):
            forum = request.guard.forum

    Requirement ordering matters — requirements are evaluated in declaration
    order and short-circuit on first failure. Place cheap preconditions
    (authenticated, not_banned) before expensive resource resolvers.
    """

    @classmethod
    def register(
        cls, name: str, factory: Callable[..., GuardRequirement]
    ) -> Callable[..., GuardRequirement]:
        """Attach an additional requirement factory as ``Require.<name>``.

        The extension point for opt-in packages that ship their own
        requirements (organizations register ``org_member``/``org_role``/
        ``org_permission`` here). It inverts the dependency: the guard package
        never imports the packages that extend it, and an application that
        installs none of them sees the built-in surface unchanged.

        Duplicate policy: registering the same factory again under the same
        name is a no-op, and registering a different one under a bound name —
        including a built-in requirement — raises, so two installers in one
        process cannot silently swap the meaning of a requirement name out from
        under composed guard chains.

        Args:
            name: Attribute name to expose on ``Require``. Must not collide with
                a built-in requirement.
            factory: Callable returning a :class:`GuardRequirement`.

        Returns:
            The factory, so this also reads as a decorator.

        Raises:
            ValueError: The name is already bound to a different object.
        """
        with _register_lock:
            # dynamic-attr: the attribute NAME is supplied by the registering
            # package at runtime — this is the registry write itself, which no
            # static attribute access can express.
            existing = getattr(cls, name, None)
            if existing is not None and existing is not factory:
                raise ValueError(
                    f"Require.{name} is already registered; a requirement name "
                    f"has one meaning per process."
                )
            # dynamic-attr: see above — binding the runtime-named factory.
            setattr(cls, name, staticmethod(factory))
        return factory

    @staticmethod
    def authenticated(*, redirect_url: str | None = None) -> GuardRequirement:
        """Require an authenticated user (session dict with 'id' key).

        Args:
            redirect_url: If set, redirect unauthenticated users instead of 401.
        """
        # None (answer 401) and "" (redirect to the empty URL) are different
        # declarations, so they are different factory keys.
        return _declare(
            (
                "authenticated" if redirect_url is None else "authenticated_redirect",
                redirect_url or "",
                "",
            ),
            "authenticated",
            lambda: _AuthenticatedCheck(redirect_url),
        )

    @staticmethod
    def staff() -> GuardRequirement:
        """Require staff access.

        Checks (in order):
        1. RBAC groups for "staff" (via ``user.in_group()``)
        2. Timeline "staff" status (cached — shared across guard chain)

        Denies with ``NOT_STAFF``, which carries the same 403 as ``FORBIDDEN``
        and is the reason this refusal actually has. It matters because the
        denial metric is labelled by reason: every guard refusal used to arrive
        as ``forbidden``, so an operator watching
        ``hyperdjango_guard_denials_total`` could not tell "this caller is not
        staff" — a routine and usually benign denial on an admin surface — from
        a resource-level refusal that may be someone probing.
        """
        return _declare(("staff", "", ""), "staff", _StaffCheck)

    @staticmethod
    def group(group_name: str, *, deny_message: str = "") -> GuardRequirement:
        """Require the user to be a member of a named RBAC group.

        Uses ``user.in_group()`` — O(1) frozenset membership check.
        No DB query — groups are resolved at authentication time.
        """
        return _declare(
            ("group", group_name, deny_message),
            f"group:{group_name}",
            lambda: _GroupCheck(
                group_name, deny_message or f"Requires {group_name} role"
            ),
        )

    @staticmethod
    def role(role_name: str, *, deny_message: str = "") -> GuardRequirement:
        """Require the user to have a named RBAC role (alias for ``group()``).

        Semantically identical to ``Require.group(role_name)`` — roles ARE
        groups in the HyperDjango RBAC model. This alias reads more naturally
        in role-based contexts: ``@guard(Require.role("admin"))``.
        """
        return Require.group(role_name, deny_message=deny_message)

    @staticmethod
    def permission(codename: str, *, deny_message: str = "") -> GuardRequirement:
        """Require the user to have a specific RBAC permission codename.

        Uses ``user.has_perm()`` — checks permissions frozenset and
        superuser group bypass. O(1) lookups, no DB query.
        """
        return _declare(
            ("permission", codename, deny_message),
            f"permission:{codename}",
            lambda: _PermissionCheck(
                codename, deny_message or f"Requires '{codename}' permission"
            ),
        )

    @staticmethod
    def field_access(
        field_name: str, model_name: str, *, level: str = "writable"
    ) -> GuardRequirement:
        """Require the user has a specific field-level access on a model.

        Checks ``user.field_access`` (populated at login from RBAC
        FieldPermission table). The field must have at least the requested
        ``level``: "writable" (default), "readonly", or any non-"hidden".

        No DB query — field permissions are cached in the session.
        """
        _LEVEL_RANK = {"hidden": 0, "readonly": 1, "writable": 2}
        required_rank = _LEVEL_RANK.get(level, 2)

        async def _evaluate(request: Any, ctx: GuardContext) -> GuardDenial | None:
            user = request.user
            if user is None or not user.is_authenticated:
                return GuardDenial(
                    DenyReason.NOT_AUTHENTICATED, "Authentication required"
                )
            # Superuser bypasses all field restrictions
            if user.in_group("superuser"):
                return None
            field_access = _session_extra(user, "field_access") or {}
            model_fields = field_access.get(model_name) or {}
            # Fail CLOSED: an ABSENT field or an UNKNOWN/typo'd level defaults to
            # the most restrictive access ("hidden", rank 0), never "writable".
            # The old "writable" default meant a missing field-permission row —
            # or a single typo in the stored access level — silently granted full
            # access, and an empty/partial field_access map (e.g. from a login
            # RBAC hiccup) opened every field.
            actual_level = model_fields.get(field_name, "hidden")
            actual_rank = _LEVEL_RANK.get(actual_level, 0)
            if actual_rank >= required_rank:
                return None
            return GuardDenial(
                DenyReason.FORBIDDEN,
                f"Insufficient access to {model_name}.{field_name} (need {level}, have {actual_level})",
            )

        return GuardRequirement(
            kind=RequirementKind.PRECONDITION,
            name=f"field_access:{model_name}.{field_name}:{level}",
            evaluate_fn=_evaluate,
        )

    @staticmethod
    def not_banned() -> GuardRequirement:
        """Require the authenticated user is not banned.

        Checks session dict and timeline (cached) — EITHER source denies.
        Fail-closed on DB errors.
        """

        async def _evaluate(request: Any, ctx: GuardContext) -> GuardDenial | None:
            user = request.user
            if user is None or not user.is_authenticated:
                return GuardDenial(
                    DenyReason.NOT_AUTHENTICATED, "Authentication required"
                )

            if _session_extra(user, "is_banned", False):
                return GuardDenial(DenyReason.FORBIDDEN, "Your account is suspended")

            user_id = user.id
            if user_id is not None:
                statuses = await _get_cached_active_statuses(user_id, ctx)
                if statuses is _TIMELINE_ERROR:
                    # Genuine DB error — FAIL CLOSED (deny), per the docstring.
                    # Never let a ban check silently pass during a DB outage.
                    return GuardDenial(
                        DenyReason.FORBIDDEN, "Account status check unavailable"
                    )
                if statuses is _TIMELINE_UNAVAILABLE:
                    # No timeline DB configured AND session flag was False — allow
                    return None
                if "banned" in statuses:
                    return GuardDenial(
                        DenyReason.FORBIDDEN, "Your account is suspended"
                    )

            return None

        return GuardRequirement(
            kind=RequirementKind.PRECONDITION,
            name="not_banned",
            evaluate_fn=_evaluate,
        )

    @staticmethod
    def not_muted() -> GuardRequirement:
        """Require the authenticated user is not muted.

        Checks session dict and timeline (cached) — EITHER source denies.
        Fail-closed on DB errors.
        """

        async def _evaluate(request: Any, ctx: GuardContext) -> GuardDenial | None:
            user = request.user
            if user is None or not user.is_authenticated:
                return GuardDenial(
                    DenyReason.NOT_AUTHENTICATED, "Authentication required"
                )

            if _session_extra(user, "is_muted", False):
                return GuardDenial(DenyReason.FORBIDDEN, "Your account has been muted")

            user_id = user.id
            if user_id is not None:
                statuses = await _get_cached_active_statuses(user_id, ctx)
                if statuses is _TIMELINE_ERROR:
                    # Genuine DB error — FAIL CLOSED (deny), per the docstring.
                    return GuardDenial(
                        DenyReason.FORBIDDEN, "Account status check unavailable"
                    )
                if statuses is _TIMELINE_UNAVAILABLE:
                    return None
                if "muted" in statuses:
                    return GuardDenial(
                        DenyReason.FORBIDDEN, "Your account has been muted"
                    )

            return None

        return GuardRequirement(
            kind=RequirementKind.PRECONDITION,
            name="not_muted",
            evaluate_fn=_evaluate,
        )

    @staticmethod
    def no_active_status(
        category: str,
        status: str,
        *,
        deny_message: str = "",
        entity_type: str = "user",
        fallback_flag: str = "",
    ) -> GuardRequirement:
        """Deny if the authenticated user has an active timeline status.

        Queries the StatusTimeline for the user's entity. Falls back to
        checking ``fallback_flag`` on the session dict ONLY when the
        timeline table doesn't exist yet (ImportError/DB setup).

        Fail-closed: if the timeline query errors for any other reason
        (DB down, programming bug), access is DENIED with logging.
        """

        async def _evaluate(request: Any, ctx: GuardContext) -> GuardDenial | None:
            user = request.user
            if user is None or not user.is_authenticated:
                return GuardDenial(
                    DenyReason.NOT_AUTHENTICATED, "Authentication required"
                )

            user_id = user.id
            if user_id is None:
                return GuardDenial(
                    DenyReason.NOT_AUTHENTICATED, "Authentication required"
                )

            msg = deny_message or f"Access denied: {status}"

            # Try timeline
            try:
                tl = get_timeline()
                if await tl.is_active(entity_type, user_id, status):
                    return GuardDenial(DenyReason.FORBIDDEN, msg)
                return None  # Timeline says no active status — allow
            except RuntimeError:
                # No database configured yet — fall through to session flag
                pass
            # A real DB error is converted to a FORBIDDEN denial (fail CLOSED).
            # RuntimeError "no db configured" and a not-yet-provisioned
            # timeline table both fall through to the session flag instead.
            # blind-except: security decision — DB error fails CLOSED (deny).
            except Exception as exc:
                if not _timeline_table_missing(exc):
                    # Real DB error or bug — fail closed (deny), log category
                    logger.error(
                        "[GUARD] Timeline lookup failed for {cat}, denying access",
                        cat=f"{category}/{status}",
                    )
                    return GuardDenial(DenyReason.FORBIDDEN, msg)

            # Fallback: session flag (only when timeline unavailable)
            if fallback_flag and _session_extra(user, fallback_flag, False):
                return GuardDenial(DenyReason.FORBIDDEN, msg)

            return None

        return GuardRequirement(
            kind=RequirementKind.PRECONDITION,
            name=f"no_active_status:{category}/{status}",
            evaluate_fn=_evaluate,
        )

    @staticmethod
    def has_active_status(
        category: str,
        status: str,
        *,
        deny_message: str = "",
        entity_type: str = "user",
        fallback_flag: str = "",
    ) -> GuardRequirement:
        """Require the authenticated user HAS an active timeline status.

        Falls back to session dict flag ONLY when timeline is unavailable.
        If timeline is available and says "no", fallback is NOT checked —
        timeline is the source of truth.
        """

        async def _evaluate(request: Any, ctx: GuardContext) -> GuardDenial | None:
            user = request.user
            if user is None or not user.is_authenticated:
                return GuardDenial(
                    DenyReason.NOT_AUTHENTICATED, "Authentication required"
                )

            user_id = user.id
            if user_id is None:
                return GuardDenial(
                    DenyReason.NOT_AUTHENTICATED, "Authentication required"
                )

            msg = deny_message or f"Required status: {status}"
            timeline_available = False

            # Try timeline
            try:
                tl = get_timeline()
                if await tl.is_active(entity_type, user_id, status):
                    return None  # Has status — allow
                timeline_available = True  # Timeline answered — it's authoritative
            except RuntimeError:
                # No database configured yet — fall through to session flag
                pass
            # A real DB error is converted to a FORBIDDEN denial (fail CLOSED).
            # RuntimeError "no db configured" and a not-yet-provisioned
            # timeline table both fall through to the session flag instead.
            # blind-except: security decision — DB error fails CLOSED (deny).
            except Exception as exc:
                if not _timeline_table_missing(exc):
                    # Real DB error — fail closed (deny)
                    logger.error(
                        "[GUARD] Timeline lookup failed for {cat}, denying access",
                        cat=f"{category}/{status}",
                    )
                    return GuardDenial(DenyReason.FORBIDDEN, msg)

            # If timeline answered "no", that's final — don't check fallback
            if timeline_available:
                return GuardDenial(DenyReason.FORBIDDEN, msg)

            # Fallback: session flag (only when timeline unavailable)
            if fallback_flag and _session_extra(user, fallback_flag, False):
                return None  # Has flag — allow

            return GuardDenial(DenyReason.FORBIDDEN, msg)

        return GuardRequirement(
            kind=RequirementKind.PRECONDITION,
            name=f"has_active_status:{category}/{status}",
            evaluate_fn=_evaluate,
        )

    @staticmethod
    def api_key() -> GuardRequirement:
        """Require a valid API key (set by APIKeyAuth middleware)."""
        return _declare(("api_key", "", ""), "api_key", _APIKeyCheck)

    @staticmethod
    def rate(action: str, limit: int, *, window_seconds: int) -> GuardRequirement:
        """Admit at most ``limit`` uses of ``action`` per ``window`` seconds, per caller.

        The caller is the signed-in account (else the client address), and
        the count is kept by the process's configured limiter
        (:func:`hyperdjango.ratelimit.rate_limiter`, ``RATE_LIMIT_BACKEND``) —
        with ``"database"`` one limit across every server process. A refusal
        is a 429 carrying ``Retry-After``. Every route naming the same
        ``action`` spends the same budget.
        """
        if not action:
            raise ValueError("Require.rate: an action names the budget it spends")
        if limit < 1 or window_seconds < 1:
            raise ValueError(
                f"Require.rate({action!r}, {limit}, window_seconds={window_seconds}): a limit "
                "admits at least one use in a window of at least one second"
            )
        return _declare(
            ("rate", f"{action}:{limit}:{window_seconds}", ""),
            f"rate:{action}",
            lambda: _RateCheck(action, limit, window_seconds),
        )

    @staticmethod
    def superuser() -> GuardRequirement:
        """Require the authenticated user is a superuser.

        Checks session ``groups`` list for "superuser" (RBAC groups —
        populated at login via ``build_session_data()``).
        """
        return _declare(("superuser", "", ""), "superuser", _SuperuserCheck)

    @staticmethod
    def resource(
        key: str,
        *,
        resolver: Callable[..., Coroutine[Any, Any, object | None]],
        from_path: str | None = None,
        deny_message: str = "",
    ) -> GuardRequirement:
        """Resolve a named resource and store it in guard context.

        Args:
            key: Name for the resolved resource (e.g., "forum", "post").
                 Accessible as request.guard.<key> after evaluation.
            resolver: Async callable(request, guard_context, path_val) -> resource | None.
                      Return None to trigger 404. Raise HTTPException for custom errors.
                      The resolver receives the full request and accumulated guard context,
                      so it can access previously-resolved resources.
            from_path: If set, extract this path parameter and pass it as the third
                       positional arg to the resolver. Convenience for single-param lookups.
            deny_message: Custom 404 message when resolver returns None.
        """

        async def _evaluate(request: Any, ctx: GuardContext) -> GuardDenial | None:
            if from_path is not None:
                # A route that does not capture `from_path` is a guard mounted
                # on the wrong route, not a missing resource: refused by name,
                # never a 404 that hides it.
                path_val = require_path_param(
                    f"guard resolve({key!r})", request.path_params, from_path
                )
                result = await resolver(request, ctx, path_val)
            else:
                result = await resolver(request, ctx)
            if result is None:
                return GuardDenial(
                    DenyReason.RESOURCE_NOT_FOUND,
                    deny_message or f"{key.capitalize()} not found",
                )
            ctx.resources[key] = result
            return None

        return GuardRequirement(
            kind=RequirementKind.RESOURCE,
            name=f"resource:{key}",
            evaluate_fn=_evaluate,
            resource_key=key,
        )

    @staticmethod
    def check(
        name: str,
        *,
        fn: Callable[..., Coroutine[Any, Any, GuardDenial | None]],
    ) -> GuardRequirement:
        """Custom async check — full control over evaluation.

        Args:
            name: Human-readable requirement name for logging.
            fn: Async callable(request, guard_context) -> GuardDenial | None.
                Return None to pass, return GuardDenial to deny.
        """
        return GuardRequirement(
            kind=RequirementKind.CUSTOM,
            name=name,
            evaluate_fn=fn,
        )

    @staticmethod
    def any_of(*requirements: GuardRequirement) -> GuardRequirement:
        """OR composition — pass if ANY requirement passes.

        Short-circuits on first pass. If all fail, returns the last denial.
        Each alternative gets a snapshot of the context to prevent partial
        side effects from failing alternatives.
        """

        async def _evaluate(request: Any, ctx: GuardContext) -> GuardDenial | None:
            last_denial: GuardDenial | None = None
            for req in requirements:
                # Snapshot resources AND metadata before this alternative runs.
                # If it fails, roll back to prevent partial side effects.
                # NOTE: shallow copy — requirement evaluators must NOT mutate
                # objects already in ctx.resources from prior requirements.
                res_snapshot = dict(ctx.resources)
                meta_snapshot = dict(ctx.metadata)
                result = await req.evaluate_fn(request, ctx)
                if result is None:
                    return None  # Passed — keep any changes it made
                # Failed — roll back both resources and metadata
                ctx.resources.clear()
                ctx.resources.update(res_snapshot)
                ctx.metadata.clear()
                ctx.metadata.update(meta_snapshot)
                last_denial = result
            return last_denial  # All failed

        names = " | ".join(r.name for r in requirements)
        return GuardRequirement(
            kind=RequirementKind.CUSTOM,
            name=f"any_of({names})",
            evaluate_fn=_evaluate,
        )

    @staticmethod
    def policy(
        resource_action: str,
        *,
        registry: object,  # PolicyRegistry (typed as object to avoid circular import)
        resource_dict_fn: Callable[..., dict[str, object]] | None = None,
    ) -> GuardRequirement:
        """Evaluate a compiled policy from a PolicyRegistry.

        Bridges Phase 1 (@guard decorator) with Phase 3 (policy files).
        Extracts user dict from request.user and resource dict from
        previously-resolved guard context resources.

        Args:
            resource_action: "Resource.action" string (e.g., "Forum.write_post").
            registry: PolicyRegistry instance with loaded policies.
            resource_dict_fn: Optional callable(request, ctx) -> dict that provides
                              the resource dict for evaluation. If None, an empty
                              dict is used (useful for user-only checks like
                              "allow read where { user.is_staff = true }").

        Usage:
            @guard(
                Require.authenticated(),
                Require.resource("forum", resolver=resolve_forum, from_path="name"),
                Require.policy("Forum.write_post", registry=registry,
                               resource_dict_fn=lambda r, ctx: {
                                   "is_archived": ctx.forum.is_archived,
                                   "is_locked": ctx.forum.is_locked,
                                   "is_public": ctx.forum.is_public,
                               }),
            )
        """
        parts = resource_action.split(".", 1)
        if len(parts) != 2:
            msg = f"Invalid resource_action {resource_action!r} — expected 'Resource.action'"
            raise ValueError(msg)
        resource_name, action = parts

        async def _evaluate(request: Any, ctx: GuardContext) -> GuardDenial | None:
            # Zig bytecode evaluator requires a real dict for PyDict_GetItemString FFI
            user = request.user
            if user is not None and user.is_authenticated:
                user_dict = user._data if isinstance(user, SessionUser) else {}
            else:
                user_dict = {}
            if resource_dict_fn is not None:
                resource_dict = resource_dict_fn(request, ctx)
            else:
                resource_dict = {}

            try:
                allowed = registry.evaluate(
                    resource_name, action, user_dict, resource_dict
                )
            # Any policy-evaluation error (Zig bytecode/FFI fault, bad policy) is
            # converted to a FORBIDDEN denial (fail CLOSED) and logged with
            # traceback so misconfigurations are visible.
            # blind-except: security decision — eval error fails CLOSED (deny).
            except Exception:
                # Fail closed: evaluation error = deny. Log so misconfigurations
                # are visible rather than silently swallowed.
                logger.exception(
                    "[GUARD] Policy evaluation error for {ra}",
                    ra=resource_action,
                )
                return GuardDenial(
                    DenyReason.FORBIDDEN, f"Policy evaluation error: {resource_action}"
                )
            if allowed:
                return None
            return GuardDenial(
                DenyReason.FORBIDDEN, f"Policy denied: {resource_action}"
            )

        return GuardRequirement(
            kind=RequirementKind.CUSTOM,
            name=f"policy:{resource_action}",
            evaluate_fn=_evaluate,
        )
