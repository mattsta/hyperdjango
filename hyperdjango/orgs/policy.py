"""Organization policy — the one object that selects the product shape.

Two product shapes fall out of the same code, differing only in this policy:

- **Multi-membership**: a user account is global, belongs to many
  organizations, may own a personal organization, and switches the active
  organization per request or per session.
- **Organization-first**: the product is built around organizations; a user
  belongs to exactly one, joins by invitation, and the organization is implied
  on every request.

The policy is read once from settings (:meth:`OrgPolicy.from_settings`) and is
immutable thereafter, so every subsystem that consults it — resolver, guard,
session materialization, the membership write authority — observes one
consistent configuration for the process lifetime.

Usage:
    from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode

    policy = OrgPolicy.from_settings()
    if policy.membership is MembershipMode.SINGLE:
        ...

    # A product shape, with the service's own decisions on top:
    policy = OrgPolicy.preset(OrgShape.ORG_FIRST, exempt_paths=("/welcome",))

    # An explicit policy, bypassing settings (tests, embedded apps):
    policy = OrgPolicy(
        membership=MembershipMode.SINGLE,
        signup=SignupMode.INVITE,
        allow_switch=False,
    )
"""

import enum
from dataclasses import dataclass, field, replace

from hyperdjango.conf import get_setting
from hyperdjango.enums import Enum
from hyperdjango.exceptions import register_exception_status
from hyperdjango.immortal import immortal, pin_class
from hyperdjango.pathprefix import under_prefix


class OrgPolicyError(ValueError):
    """A policy rule was violated.

    Raised both by :class:`OrgPolicy` construction (a contradictory or
    malformed configuration) and by the membership write authority when a
    request would break the configured shape — for example a second membership
    for a user under :attr:`MembershipMode.SINGLE`.

    Registered as HTTP 409 with a safe detail so a policy violation that
    escapes a handler becomes an accurate "conflict" response naming the rule,
    never an opaque 500.
    """


register_exception_status(OrgPolicyError, 409, safe_detail=True)


class MembershipMode(Enum):
    """How many organizations one user account may belong to."""

    MULTI = "multi"
    """A user may belong to many organizations."""

    SINGLE = "single"
    """A user belongs to exactly one organization; a second is refused."""


class SignupMode(Enum):
    """How users and organizations come into existence."""

    OPEN = "open"
    """Any authenticated user may create an organization."""

    INVITE = "invite"
    """Users join only through an invite; organization creation is privileged."""


class OrgShape(Enum):
    """The two organizational products, as starting points for a policy.

    Every organization-aware service was translating "which product is this"
    into the same five policy knobs by hand. A shape names the product;
    :meth:`OrgPolicy.preset` turns it into the policy that product means, and
    a service overrides only what is genuinely its own decision.
    """

    ORG_FIRST = "org_first"
    """The product is built around organizations: one membership per account,
    joined by invitation, implied on every request (no switching), and a
    request that resolves to no organization is denied."""

    WORKSPACES = "workspaces"
    """Accounts are global and belong to many organizations: anyone may create
    one, every account gets a personal organization at sign-up, a request may
    switch among its memberships, and having none is a transient state rather
    than an error."""

    @classmethod
    def for_membership(cls, membership: MembershipMode | str) -> OrgShape:
        """The shape a membership mode (or its setting value) implies:
        ``single`` is organization-first, ``multi`` is workspaces."""
        mode = (
            membership
            if isinstance(membership, MembershipMode)
            else _mode(MembershipMode, "membership", membership)
        )
        return cls.ORG_FIRST if mode is MembershipMode.SINGLE else cls.WORKSPACES


def _header_setting() -> str:
    """The organization header: the ``ORG_HEADER`` setting."""
    return str(get_setting("ORG_HEADER"))


@dataclass(slots=True, frozen=True)
class OrgPolicy:
    """Immutable configuration selecting the organizational product shape.

    Attributes:
        membership: Whether a user may belong to many organizations or one.
        signup: Whether organization creation is open or invite-gated.
        personal_org: Auto-create a personal organization for a new user.
            Requires :attr:`MembershipMode.MULTI`, since a personal
            organization is by definition an additional membership.
        require_org: An authenticated request with no resolvable organization
            is denied rather than served without organization context.
        allow_switch: Honor a request selecting a DIFFERENT organization from
            the one its session is acting in (header or path). When False the
            session's active organization is the only one a request may act in:
            a selection naming that organization is honored, because selecting
            the organization already active switches nothing, and a selection
            naming any other is refused rather than silently downgraded. The
            organization-first shape depends on the first half — with
            ``path_prefix`` set every request under the prefix carries a
            selection, its own included.
        header: Request header carrying an explicit organization selection, as
            a slug or an id. Lowercase, matching the normalized header names
            the request layer exposes.
        path_prefix: Routing prefix for organization-scoped URLs, such as
            ``"/o/"`` for ``/o/{slug}/...``. Empty disables path selection.
        exempt_paths: Request-path prefixes :attr:`require_org` does not apply
            to. A user who belongs to no organization reaches these as an
            explicitly public, unscoped request instead of being denied — the
            door an invitee walks through to accept an invitation, or a first
            user to create an organization. Every other path stays
            fail-closed, and an exempt path grants no organization: an
            unscoped ``TenantMixin`` query under ``TENANT_STRICT`` still
            returns nothing.
        direct_add: Adding an existing user who is not a member makes them
            one at once. Off by default, because membership is something a
            user accepts: without it, adding somebody issues an invitation
            bound to their account, and nothing about them changes until they
            accept it. A product whose administrators provision accounts
            (a help desk adding its agents, an organization-first deployment
            where the operator creates the users) turns it on. A site
            superuser or an account holding ``organization.operate`` adds
            directly either way.
        invites_reserve_seats: Every live invitation holds a seat until it is
            accepted, withdrawn or expires, so an invitation the plan could not
            honour is refused when it is issued rather than when the invitee,
            having signed up, tries to accept it.
        claim_paths: Route prefixes whose next path segment NAMES the
            organization, such as ``"/api/orgs/"`` for ``/api/orgs/{slug}/...``.
            A request under one is claimed by that segment, exactly as if it
            had sent the selection header, so a client managing several
            organizations addresses one by its URL alone. The installer adds
            its own mounted router's prefix; an application rarely sets it.
            Unlike :attr:`path_prefix`, a segment naming no membership of the
            caller claims nothing (the route answers it, as a 404) rather than
            being refused here, and the ``switch`` route beneath it claims
            nothing because switching names an organization on purpose.
    """

    membership: MembershipMode = MembershipMode.MULTI
    signup: SignupMode = SignupMode.OPEN
    personal_org: bool = False
    require_org: bool = True
    allow_switch: bool = True
    # The ORG_HEADER setting, read when the policy is built: a literal here was
    # a copy of the setting's default, and a policy constructed directly
    # (OrgPolicy(...), a preset) ignored the setting.
    header: str = field(default_factory=_header_setting)
    path_prefix: str = ""
    exempt_paths: tuple[str, ...] = ()
    direct_add: bool = False
    invites_reserve_seats: bool = False
    claim_paths: tuple[str, ...] = ()

    def is_exempt(self, path: str) -> bool:
        """Whether ``path`` is one :attr:`require_org` does not apply to.

        An entry covers the route it names and everything under it, and nothing
        else: the match is anchored at a path-segment boundary rather than at a
        character offset. A bare ``str.startswith`` makes ``/invites`` exempt
        ``/invites-backdoor`` too — a route the operator never opened, named so
        it reads as a sibling and sorts next to the one they did open, opened by
        an entry that looks correct in the configuration file. Segment anchoring
        is what makes the written prefix mean the route it spells.
        """
        for prefix in self.exempt_paths:
            if under_prefix(path, prefix):
                return True
        return False

    def with_exempt_paths(self, *paths: str) -> OrgPolicy:
        """This policy plus ``paths``, deduplicated, order preserved.

        The installer uses it to add the exemptions its own mounted routes
        need without mutating (or replacing) the policy the application
        passed in — that object stays exactly what the application wrote.
        """
        merged = list(self.exempt_paths)
        for path in paths:
            if path not in merged:
                merged.append(path)
        return replace(self, exempt_paths=tuple(merged))

    def with_claim_paths(self, *paths: str) -> OrgPolicy:
        """This policy plus ``paths`` as claim paths, deduplicated, in order.

        The installer's way of declaring that its mounted router names the
        organization in the URL, without touching the policy the application
        passed in.
        """
        merged = list(self.claim_paths)
        for path in paths:
            if path not in merged:
                merged.append(path)
        return replace(self, claim_paths=tuple(merged))

    def __post_init__(self) -> None:
        if self.personal_org and self.membership is MembershipMode.SINGLE:
            raise OrgPolicyError(
                "personal_org requires MembershipMode.MULTI: a personal "
                "organization is an additional membership, which "
                "MembershipMode.SINGLE forbids."
            )
        if not self.header or self.header != self.header.lower():
            raise OrgPolicyError(
                f"header must be a non-empty lowercase header name, got "
                f"{self.header!r}."
            )
        if self.path_prefix and not (
            self.path_prefix.startswith("/") and self.path_prefix.endswith("/")
        ):
            raise OrgPolicyError(
                f"path_prefix must start and end with '/' (e.g. '/o/'), got "
                f"{self.path_prefix!r}."
            )
        for path in self.claim_paths:
            if not (path.startswith("/") and path.endswith("/")):
                raise OrgPolicyError(
                    f"claim_paths entries must start and end with '/' (e.g. "
                    f"'/api/orgs/'), got {path!r}: the organization is the "
                    f"segment AFTER the prefix, so the prefix must end where a "
                    f"segment begins."
                )
        for path in self.exempt_paths:
            if not path.startswith("/"):
                raise OrgPolicyError(
                    f"exempt_paths entries are request-path prefixes and must "
                    f"start with '/', got {path!r}. A relative entry would "
                    f"never match a request path and would silently leave the "
                    f"route it was meant to open closed."
                )

    @classmethod
    def preset(
        cls,
        shape: OrgShape,
        **overrides: MembershipMode | SignupMode | bool | str | tuple[str, ...],
    ) -> OrgPolicy:
        """The policy ``shape`` means, with ``overrides`` applied on top.

        ``OrgShape.ORG_FIRST``: single membership, invitation-only signup, no
        personal organization, no switching, ``require_org``.
        ``OrgShape.WORKSPACES``: many memberships, open signup, a personal
        organization per account, switching, no ``require_org``.

        An override names a policy field (``require_org=False``,
        ``exempt_paths=(...)``, ``direct_add=True``, ...); a name that is not
        one is a ``TypeError``, and a combination the policy forbids — a
        personal organization under single membership — is refused by the
        same validation any policy gets.
        """
        # A preset is built at import; its header is read again here so the
        # policy carries the ORG_HEADER in force now, as a fresh one does.
        overrides.setdefault("header", _header_setting())
        return replace(_PRESETS[OrgShape(shape)], **overrides)

    @classmethod
    def from_settings(cls) -> OrgPolicy:
        """Build the policy from the ``ORG_*`` settings.

        Raises:
            OrgPolicyError: A setting names an unknown mode, or the resulting
                combination violates a policy rule.
        """
        return cls(
            membership=_mode(
                MembershipMode, "ORG_MEMBERSHIP", get_setting("ORG_MEMBERSHIP")
            ),
            signup=_mode(SignupMode, "ORG_SIGNUP", get_setting("ORG_SIGNUP")),
            personal_org=bool(get_setting("ORG_PERSONAL")),
            require_org=bool(get_setting("ORG_REQUIRE")),
            allow_switch=bool(get_setting("ORG_ALLOW_SWITCH")),
            header=str(get_setting("ORG_HEADER")),
            path_prefix=str(get_setting("ORG_PATH_PREFIX")),
            exempt_paths=_paths(get_setting("ORG_EXEMPT_PATHS")),
            direct_add=bool(get_setting("ORG_DIRECT_ADD")),
            invites_reserve_seats=bool(get_setting("ORG_INVITES_RESERVE_SEATS")),
        )


#: What each shape means before a service overrides anything.
_PRESETS: frozendict[OrgShape, OrgPolicy] = frozendict(
    {
        OrgShape.ORG_FIRST: OrgPolicy(
            membership=MembershipMode.SINGLE,
            signup=SignupMode.INVITE,
            personal_org=False,
            require_org=True,
            allow_switch=False,
        ),
        OrgShape.WORKSPACES: OrgPolicy(
            membership=MembershipMode.MULTI,
            signup=SignupMode.OPEN,
            personal_org=True,
            require_org=False,
            allow_switch=True,
        ),
    }
)


def pin_policy(policy: OrgPolicy) -> OrgPolicy:
    """Pin ``policy`` and every value the resolver reads off it; return it.

    The organization resolver reads the policy's header name, prefixes and
    flags on every request, and a policy built from settings holds ordinary
    strings and tuples — each a reference count every serving thread writes.
    A policy is the process's configuration, built once at installation and
    read until exit, which is what makes it legal to pin (the enums and bools
    are the interpreter's own immortal objects already).
    """
    immortal(policy.header)
    immortal(policy.path_prefix)
    for paths in (policy.exempt_paths, policy.claim_paths):
        for path in paths:
            immortal(path)
        immortal(paths)
    return immortal(policy)


def _paths(raw: object) -> tuple[str, ...]:
    """Split a comma-separated ``ORG_EXEMPT_PATHS`` value into prefixes.

    Blank entries are dropped rather than kept: an empty prefix matches every
    path, so a trailing comma would silently disable ``require_org`` for the
    whole application.
    """
    return tuple(part.strip() for part in str(raw).split(",") if part.strip())


def _mode[E: "enum.Enum"](enum_cls: type[E], setting: str, raw: object) -> E:
    """Resolve one enum-valued ``ORG_*`` setting value, naming the valid values
    on failure rather than surfacing a bare enum lookup error."""
    text = str(raw)
    try:
        return enum_cls(text)
    except ValueError:
        valid = ", ".join(repr(m.value) for m in enum_cls)
        raise OrgPolicyError(
            f"{setting}={text!r} is not a valid {enum_cls.__name__}; "
            f"expected one of {valid}."
        ) from None


# Read by the resolver on every organization-scoped request, and its two mode
# enums compared there.
for _policy_class in (OrgPolicy, MembershipMode, SignupMode):
    pin_class(_policy_class)

del _policy_class


__all__ = [
    "MembershipMode",
    "OrgPolicy",
    "OrgPolicyError",
    "OrgShape",
    "SignupMode",
    "pin_policy",
]
