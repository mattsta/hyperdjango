"""
User, Group, Permission models for HyperApp standalone auth.

No Django dependency. Uses HyperApp's Model + Database layer with pg.zig.
Password hashing via argon2id (argon2-cffi).
"""

import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from dataclasses import field as dc_field
from datetime import datetime
from typing import ClassVar, Final

from hyperdjango.audit import ActivityEvent
from hyperdjango.auth.passwords import (
    needs_rehash,
    verify_password,
)
from hyperdjango.auth.validators import hash_chosen_password
from hyperdjango.constraints import Check
from hyperdjango.database import get_db
from hyperdjango.emailaddr import EMAIL_PATTERN, is_valid_email
from hyperdjango.enums import StrEnum
from hyperdjango.expressions import Q
from hyperdjango.generations import AuthGeneration
from hyperdjango.immortal import immortal, object_setattr, pin_class
from hyperdjango.limits import max_limit
from hyperdjango.migrations import provision_tables
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    Field,
    Index,
    Model,
    generate_ddl_for_model,
)
from hyperdjango.native import fast_json_dumps, fast_json_loads
from hyperdjango.pgtypes import INTEGER_COLUMN_RANGES
from hyperdjango.tenantref import TenantKind
from hyperdjango.types import RuleConfigDict
from hyperdjango.validation.core import BaseModel, ValidationError
from hyperdjango.write_authority import WriteAuthority

# ── Identity normalization ──────────────────────────────────────────────────
# Usernames are canonicalized to a single Unicode form so that
# visually-identical strings with different code-point sequences (NFC vs NFD
# composed accents, compatibility variants) collapse to ONE key. Without this,
# such variants create distinct rows and slip past the unique constraint /
# lookups. Applied at the User construction choke point (write) and exported so
# any lookup path can canonicalize its query key identically (read). ASCII is
# unchanged, so existing ASCII usernames are unaffected. Stored email addresses
# are ASCII by the account address rule, so only a lookup key needs folding
# (``normalize_email``); construction refuses a non-ASCII address as given.


def normalize_username(username: str) -> str:
    """Canonicalize a username for storage and lookup.

    Uses NFKC — the standard normalization for identifiers — so both
    NFC/NFD sequences and compatibility variants (e.g. fullwidth forms) of
    the same characters fold to one key. ASCII input is returned unchanged.
    """
    return unicodedata.normalize("NFKC", username)


def normalize_email(email: str) -> str:
    """Canonicalize an email lookup key to NFC.

    Stored account addresses are ASCII (the account address rule), which NFC
    leaves unchanged; a lookup key typed in another canonical spelling (a
    KELVIN SIGN for ``K``) folds to the stored form here. NFC is the form
    email infrastructure expects. The local part is case- and
    code-point-sensitive per RFC 5321, so it is deliberately NOT lowercased —
    only the Unicode composition form is canonicalized. ASCII is unchanged.
    """
    return unicodedata.normalize("NFC", email)


class PrincipalVia(StrEnum):
    """How the principal standing as ``request.user`` was established.

    Every principal type answers ``via`` — ``User``, ``SessionUser``,
    ``AnonymousUser``, and the key principals — so a reader that must tell a
    person from a machine (an audit payload, a "who am I" answer, a route only
    a person may call) reads ``request.user.via`` and never branches on which
    object it was handed or on ``request.api_principal``.

    A string enum: it compares equal to its value and serializes as it, so
    ``user.via == "api_key"`` and a JSON payload carrying it read the same as
    the string they replace.
    """

    #: A person signed in: a session, or the account a session loaded.
    SESSION = "session"
    #: An API key a person minted, acting as that person.
    API_KEY = "api_key"
    #: A credential no person holds: an organization-owned key (a service
    #: account) acting as the organization or one of its roles.
    SERVICE = "service"
    #: Nobody authenticated.
    ANONYMOUS = "anonymous"


# ── Rule configuration types ────────────────────────────────────────────────
# Each rule_type has a specific config shape. These are the canonical types.


@dataclass(slots=True)
class IsOwnerConfig:
    """Config for is_owner rule: check if user owns the object."""

    owner_field: str = "user_id"


@dataclass(slots=True)
class TimeWindowConfig:
    """Config for time_window rule: restrict access to time range."""

    start: str = "00:00"
    end: str = "23:59"
    timezone: str = "UTC"


@dataclass(slots=True)
class IpRangeConfig:
    """Config for ip_range rule: restrict access to CIDR ranges."""

    ranges: list[str] = dc_field(default_factory=list)


@dataclass(slots=True)
class FieldMatchConfig:
    """Config for field_match rule: check object field against allowed values."""

    field_name: str = ""
    values: list[str] = dc_field(default_factory=list)


@dataclass(slots=True)
class CustomRuleConfig:
    """Config for custom rule: call a Python function by module path."""

    module: str = ""
    function: str = ""


# Union of all rule config types. Custom evaluators use RuleConfigDict.
RuleConfig = (
    IsOwnerConfig
    | TimeWindowConfig
    | IpRangeConfig
    | FieldMatchConfig
    | CustomRuleConfig
    | RuleConfigDict
)


def parse_rule_config(rule_type: str, data: RuleConfigDict) -> RuleConfig:
    """Parse a raw dict into the appropriate typed RuleConfig for the given rule_type."""
    if rule_type == "is_owner":
        return IsOwnerConfig(**{k: v for k, v in data.items() if k == "owner_field"})
    if rule_type == "time_window":
        return TimeWindowConfig(
            **{k: v for k, v in data.items() if k in ("start", "end", "timezone")}
        )
    if rule_type == "ip_range":
        return IpRangeConfig(**{k: v for k, v in data.items() if k == "ranges"})
    if rule_type == "field_match":
        return FieldMatchConfig(
            field_name=data.get("field", ""),
            values=data.get("values", []),
        )
    if rule_type == "custom":
        return CustomRuleConfig(
            **{k: v for k, v in data.items() if k in ("module", "function")}
        )
    # Unknown rule type — return raw dict for extensibility
    return data


def rule_config_to_dict(config: RuleConfig) -> RuleConfigDict:
    """Convert a typed RuleConfig back to a plain dict for serialization."""
    if isinstance(config, dict):
        return config
    d = asdict(config)
    # FieldMatchConfig uses field_name internally but serializes as "field"
    if isinstance(config, FieldMatchConfig):
        d["field"] = d.pop("field_name")
    return d


def rule_config_to_json(config: RuleConfig) -> str:
    """Serialize a RuleConfig to a JSON string for database storage."""
    return fast_json_dumps(rule_config_to_dict(config)).decode()


def rule_config_from_json(rule_type: str, raw: str | RuleConfigDict) -> RuleConfig:
    """Deserialize a JSON string or dict into a typed RuleConfig."""
    if isinstance(raw, str):
        raw = fast_json_loads(raw)
    return parse_rule_config(rule_type, raw)


#: Containers that are iterable but are not containers of NAMES. A bare string
#: would grant its individual characters and a mapping would grant its KEYS, so
#: a stored ``{"staff": False}`` must not read as membership of ``staff``.
#: Hoisted because ``isinstance(raw, str | bytes | Mapping)`` builds a fresh
#: union object on every call, and this runs several times per authenticated
#: request.
_NOT_NAME_CONTAINERS = (str, bytes, Mapping)


def _role_set(raw: object) -> frozenset[str]:
    """Role names out of whatever container the session store handed back.

    A JSON store gives a list; an in-memory one gives back exactly what was put
    in — a tuple, a set, a frozenset, a materialized generator. All of them
    name the same roles, and an authorization answer that differs by which one
    arrived is a defect, so every container of names collapses to one frozenset
    here.

    The list and tuple cases are answered by an exact type check before the
    general one. Both are containers of names by construction, so the answer is
    the same either way — but the general path asks ``isinstance`` against two
    abstract base classes, and an ABC check runs Python code. This function is
    on every authenticated request (groups, permissions, and once per
    materialized organization membership), where that cost is most of what
    building a session user costs at all.
    """
    if type(raw) is list or type(raw) is tuple:
        return frozenset(map(str, raw))
    if (
        raw is None
        or isinstance(raw, _NOT_NAME_CONTAINERS)
        or not isinstance(raw, Iterable)
    ):
        return frozenset()
    return frozenset(str(role) for role in raw)


@dataclass(slots=True, frozen=True, init=False)
class MembershipEntry:
    """One organization the session's user is an active member of.

    The constructor is written out because a frozen dataclass's generated one
    assigns through a closure cell per field, and one entry is built per
    membership every time an organization-scoped session is decoded. Frozen is
    kept: these are cached on the session user and read by guards.

    The session store is JSON, so an entry travels as a dict — but that dict is
    a wire format, not an interface. :meth:`to_session` and
    :meth:`from_session` are the only two places that know its keys; every
    reader asks for an attribute and gets a decided type, so ``roles`` is a
    ``frozenset`` however the store round-tripped it, and adding a field is one
    edit rather than a grep across every consumer.

    ``roles`` holds the roles granted inside THIS organization, plus the
    user's global roles — a global grant holds in every organization, so a
    request claiming a non-active membership gets exact role checks with no
    session rewrite, and gets the same answer the active organization gives.

    Attributes:
        id: The organization's primary key — the tenant id.
        slug: Its URL-safe name, which is what a claim carries in practice.
        name: Its display name.
        default: Whether this is the membership the user defaults into.
        roles: Role names granted to the user inside this organization.
    """

    id: int
    slug: str
    name: str
    default: bool = False
    roles: frozenset[str] = frozenset()

    def __init__(
        self,
        id: int,
        slug: str,
        name: str,
        default: bool = False,
        roles: frozenset[str] = frozenset(),
    ) -> None:
        """The signature ``@dataclass`` would have generated, written out."""
        object_setattr(self, "id", id)
        object_setattr(self, "slug", slug)
        object_setattr(self, "name", name)
        object_setattr(self, "default", default)
        object_setattr(self, "roles", roles)

    def to_session(self) -> dict[str, str | int | bool | list[str]]:
        """The JSON-storable form written into the session.

        ``roles`` is sorted so two sessions materialized from the same grants
        produce identical entries, which is what lets a stored session be
        compared and a cookie-backed one stay stable across logins.
        """
        return {
            "id": self.id,
            "slug": self.slug,
            "name": self.name,
            "default": self.default,
            "roles": sorted(self.roles),
        }

    @classmethod
    def from_session(cls, raw: dict[str, object]) -> MembershipEntry | None:
        """One entry decoded from the session store, or None if unusable.

        The store holds data this process did not construct, so the three
        fields an organization is addressed by are checked here — once, at the
        single decode point. An entry missing any of them can authorize
        nothing; it is dropped rather than left for every reader to re-handle.
        """
        org_id = raw.get("id")
        slug = raw.get("slug")
        name = raw.get("name")
        if (
            not isinstance(org_id, int)
            or isinstance(org_id, bool)
            or not isinstance(slug, str)
            or not isinstance(name, str)
        ):
            return None
        return cls(
            id=org_id,
            slug=slug,
            name=name,
            default=bool(raw.get("default")),
            roles=_role_set(raw.get("roles")),
        )


def membership_entries(raw: object) -> tuple[MembershipEntry, ...]:
    """The session's materialized membership set, decoded once.

    A sequence of entries. A mapping is refused for the same reason
    :func:`_role_set` refuses one: iterating it yields its keys, which name no
    membership.
    """
    if type(raw) is not list:
        if (
            raw is None
            or isinstance(raw, _NOT_NAME_CONTAINERS)
            or not isinstance(raw, Iterable)
        ):
            return ()
    decoded: list[MembershipEntry] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        entry = MembershipEntry.from_session(item)
        if entry is not None:
            decoded.append(entry)
    return tuple(decoded)


class User(TimestampMixin, Model):
    """HyperApp user with argon2id password hashing and permission support."""

    class Meta:
        table = "hyper_users"
        # The name its default permissions were seeded under (the admin slug).
        permission_name = "users"
        # The privilege flags are the permission checker's: it writes the
        # role they project and the column together, audits and ends
        # sessions. The password hash is the password-change verb's: a new
        # hash on a stored row must end the account's other sessions once it
        # commits and record the change, so no generic writer (a set-based
        # update, the admin's form, a REST view, loaddata) may write one; the
        # checker writes it too, for the transparent rehash of a password a
        # login just verified. The rest of the row is ordinary.
        write_authority = WriteAuthority(
            services=(
                "hyperdjango.auth.permissions.PermissionChecker",
                "hyperdjango.auth.password_change",
            ),
            columns=frozenset(
                {"is_staff", "is_superuser", "is_active", "password_hash"}
            ),
            verbs=(
                ("is_active", "PermissionChecker.set_active"),
                ("is_staff", "PermissionChecker.set_global_role"),
                ("is_superuser", "PermissionChecker.set_global_role"),
                ("password_hash", "hyperdjango.auth.change_password"),
            ),
        )
        constraints = [
            # An account's email is empty or an address, by the platform's one
            # rule (hyperdjango.emailaddr), whichever writer put it there — an
            # admin form, a set-based update, loaddata, a raw INSERT. The
            # address is what password-reset and every notification mail is
            # sent to, so a header block in it is a header injection.
            Check(
                "chk_hyper_users_email_address",
                Q(email="") | Q(email__regex=EMAIL_PATTERN),
            ),
        ]

    #: An account loaded for a request stands for the person signed in.
    via: ClassVar[PrincipalVia] = PrincipalVia.SESSION

    id: int = Field(primary_key=True, auto=True)
    username: str = Field(unique=True)
    email: str = Field(default="")
    # editable=False: never writable through a ModelSerializer. password_hash is
    # set only via set_password(); the privilege/state flags are set only by
    # privileged code (admin, RBAC), never mass-assigned from a request body.
    password_hash: str = Field(default="", exclude=True, editable=False)
    first_name: str = Field(default="")
    last_name: str = Field(default="")
    is_active: bool = Field(default=True, editable=False)
    # Django-compatible privilege flags. is_superuser grants all permissions
    # (checked in has_perm); is_staff gates admin-site access. For finer-grained
    # authorization prefer RBAC roles — Require.role("staff") or
    # user.in_group("staff"). SessionUser derives these from the groups frozenset.
    is_staff: bool = Field(default=False, editable=False)
    is_superuser: bool = Field(default=False, editable=False)
    last_login: datetime | None = Field(default=None, editable=False)

    def model_post_init(self, __context: object) -> None:
        """Normalize identity fields at the single construction choke point.

        Every ``User(...)`` construction — the account-creation write path
        (``create_user`` → ``User(...)`` → ``save()``) and DB hydration — passes
        through here, so the stored username is always canonical and the
        stored email always satisfies the ASCII address rule. This keeps the
        unique constraint honest: NFC and NFD spellings of the same name can
        never become two rows. Normalization is idempotent, so re-normalizing
        an already-canonical hydrated value is a no-op.

        Lookup/authentication paths must canonicalize their query key with
        ``normalize_username`` / ``normalize_email`` so reads match writes.
        """
        # The base hook is named rather than reached through a zero-argument
        # ``super()``: that compiles to a ``__class__`` free variable, so every
        # construction loads a closure cell — one object every thread in the
        # process shares — and one of these is built for every account row a
        # request hydrates. ``BaseModel`` is where the hook is defined; nothing
        # between it and this class on this MRO overrides it, and a subclass
        # that wanted to would override this method rather than sit under it.
        BaseModel.model_post_init(self, __context)
        if isinstance(self.username, str) and self.username:
            canonical = normalize_username(self.username)
            if canonical != self.username:
                self.username = canonical
        # The platform's one address rule, the same one the table's CHECK holds
        # every writer to: refused here so the constructing caller
        # (create_user, an admin form, a serializer's save) is told which field
        # and why, rather than meeting the constraint at INSERT. The rule
        # accepts ASCII only, and NFC leaves ASCII unchanged, so an accepted
        # address is stored exactly as given: there is no Unicode form to
        # canonicalise here. A non-ASCII address — including one whose NFC
        # form would be ASCII, such as a KELVIN SIGN for ``K`` — is refused
        # rather than silently rewritten into a different address. Lookups
        # still fold their key through ``normalize_email``.
        if isinstance(self.email, str) and self.email:
            if not is_valid_email(self.email):
                raise ValidationError("email", "Enter a valid email address")

    def set_password(self, raw_password: str):
        """Validate and hash the FIRST password of an account not yet stored.

        The password meets the configured validators (``AUTH_PASSWORD_VALIDATORS``
        or the built-in chain: length, common list, all-numeric, similarity to
        this account's names) before it is hashed, or
        ``PasswordValidationError`` names every problem and nothing changes.

        A stored account's password is CHANGED by
        :func:`hyperdjango.auth.password_change.change_password`, which also
        ends the account's other sessions once the new hash has committed and
        records the change; assigning a hash here and saving the row would do
        neither, so a row loaded from the database is refused. A rehash of a
        password that already verified goes through ``hash_password`` alone.
        """
        if self._loaded_from_db:
            raise TypeError(
                "set_password sets the first password of an account being "
                "created; change a stored account's password with "
                "hyperdjango.auth.change_password(user, new_password), which "
                "ends its other sessions once the change commits"
            )
        self.password_hash = hash_chosen_password(raw_password, self)

    def check_password(self, raw_password: str) -> bool:
        """Verify a password against the stored hash."""
        if not self.password_hash:
            return False
        return verify_password(raw_password, self.password_hash)

    def password_needs_rehash(self) -> bool:
        """Check if password hash parameters are outdated."""
        if not self.password_hash:
            return False
        return needs_rehash(self.password_hash)

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()

    @property
    def is_authenticated(self) -> bool:
        return True

    @property
    def is_anonymous(self) -> bool:
        return False

    # RBAC capability surface, uniform with SessionUser / AnonymousUser so
    # permission classes never branch on user type. NOTE: these are plain
    # (unannotated) class attributes on purpose — an annotated `name: type`
    # here would be collected by ModelMeta as a DB column. User rows do not
    # eagerly load groups/permissions, so these default to empty; admin/staff
    # status for a hydrated User is carried by the is_staff/is_superuser
    # columns (the documented fallback).
    groups = frozenset()  # frozenset[str]
    permissions = frozenset()  # frozenset[str]

    # Organization surface, uniform with SessionUser / AnonymousUser so guards
    # and resolvers never branch on user type. Same rule as above: plain
    # (unannotated) class attributes, or ModelMeta would collect them as DB
    # columns. A User row carries no materialized membership — that is session
    # state built at login by the organizations package — so these are the
    # not-installed / not-materialized defaults.
    org_id = None  # int | None
    orgs = ()  # tuple[MembershipEntry, ...]
    org_roles = frozenset()  # frozenset[str]
    org_permissions = frozenset()  # frozenset[str]

    def in_group(self, group_name: str) -> bool:
        """O(1) RBAC group membership check (parity with SessionUser)."""
        return group_name in self.groups

    def find_org(self, claim: str) -> MembershipEntry | None:
        """None: a User row carries no materialized membership (parity with
        SessionUser), so it can name no organization."""
        return None

    def org_entry(self, org_id: int) -> MembershipEntry | None:
        """None: a User row carries no materialized membership (parity with
        SessionUser), so it belongs to no organization it can be asked about."""
        return None

    def in_org_role(self, role: str) -> bool:
        """O(1) role check inside the active organization (parity with SessionUser)."""
        return role in self.org_roles

    def has_org_perm(self, perm: str) -> bool:
        """Permission check inside the active organization.

        The organization's materialized permissions union the user's global
        ones, since a global grant applies in every organization. Superusers
        bypass, matching :meth:`has_perm`.
        """
        return perm in self.org_permissions or self.has_perm(perm)

    def has_perm(self, perm: str) -> bool:
        """RBAC permission check. is_superuser grants all."""
        return perm in self.permissions or self.is_superuser

    def has_perms(self, perm_list: list[str]) -> bool:
        return all(self.has_perm(p) for p in perm_list)

    def __str__(self):
        return self.username


async def usernames_for(user_ids: Iterable[int]) -> dict[int, str]:
    """The username of each id in ``user_ids`` that names an account.

    One query for the whole set — what a report, a roster or a key list needs
    to put names beside the ids it holds. An id with no account is absent from
    the result, so a caller decides what a departed account reads as. The read
    is bounded like every listing: more ids than ``REQUEST_MAX_LIMIT`` is
    refused naming the listing, never answered in part.
    """
    wanted = sorted(set(user_ids))
    if not wanted:
        return {}
    rows = await (
        User.objects.filter(id__in=wanted)
        .values("id", "username")
        .all_within(max_limit(), what="the accounts a username lookup names")
    )
    return {row["id"]: row["username"] for row in rows}


class AnonymousUser:
    """Represents an unauthenticated user. Mirrors User/SessionUser API."""

    id = None
    pk = None
    username = ""
    email = ""
    first_name = ""
    last_name = ""
    is_active = False
    is_staff = False
    is_superuser = False
    last_login = None
    groups: frozenset[str] = frozenset()
    permissions: frozenset[str] = frozenset()
    org_id: int | None = None
    orgs: tuple[MembershipEntry, ...] = ()
    org_roles: frozenset[str] = frozenset()
    org_permissions: frozenset[str] = frozenset()
    via: PrincipalVia = PrincipalVia.ANONYMOUS

    @property
    def is_authenticated(self) -> bool:
        return False

    @property
    def is_anonymous(self) -> bool:
        return True

    @property
    def full_name(self) -> str:
        return ""

    def in_group(self, group_name: str) -> bool:
        return False

    def find_org(self, claim: str) -> MembershipEntry | None:
        return None

    def org_entry(self, org_id: int) -> MembershipEntry | None:
        return None

    def in_org_role(self, role: str) -> bool:
        return False

    def has_org_perm(self, perm: str) -> bool:
        return False

    def has_perm(self, perm: str) -> bool:
        return False

    def has_perms(self, perm_list: list[str]) -> bool:
        return False

    def get(self, key: str, default: object = None) -> object:
        return default

    def __bool__(self) -> bool:
        # Falsy so the common `if request.user:` idiom means "an authenticated
        # real user" — preserving the semantics of the None sentinel this class
        # replaced (ws27 unified anon to AnonymousUser()). `.is_authenticated`
        # stays False and the object remains non-None, so explicit
        # `is None` / `.is_authenticated` checks are unaffected. Real users
        # (User model, SessionUser) have no __bool__ and stay truthy.
        return False

    def __str__(self):
        return "AnonymousUser"


@dataclass(slots=True, frozen=True, init=False)
class OrgSessionState:
    """The organization half of a session, decoded once and then immutable.

    Held apart from :class:`SessionUser`'s own fields so an application that
    never installs the organizational layer pays nothing for it: one slot that
    stays ``None``, rather than three materialized frozensets and the three
    session lookups that produce them, on every authenticated request.

    Attributes:
        orgs: Every organization the user is an active member of.
        roles: Role names inside the ACTIVE organization.
        permissions: Permission codenames effective in the ACTIVE organization.
        by_claim: Every membership addressed by both the forms a request names
            it in — its slug, and its id — so resolving an organization claim
            is one dictionary lookup rather than a walk of the list. A string
            key is a slug and an integer key is an id, and Python never
            confuses the two, so a slug that happens to be all digits cannot
            collide with somebody else's organization id.
    """

    orgs: tuple[MembershipEntry, ...] = ()
    roles: frozenset[str] = frozenset()
    permissions: frozenset[str] = frozenset()
    by_claim: dict[str | int, MembershipEntry] = dc_field(default_factory=dict)

    def __init__(
        self,
        orgs: tuple[MembershipEntry, ...] = (),
        roles: frozenset[str] = frozenset(),
        permissions: frozenset[str] = frozenset(),
        by_claim: dict[str | int, MembershipEntry] | None = None,
    ) -> None:
        """The signature ``@dataclass`` would have generated, written out.

        Frozen AND carrying a default factory, so the generated constructor
        read six shared cells per decode — one per field for the frozen
        assignment, plus the factory and its sentinel. ``by_claim=None`` means
        "not given": the fresh empty dict the factory used to build.
        """
        object_setattr(self, "orgs", orgs)
        object_setattr(self, "roles", roles)
        object_setattr(self, "permissions", permissions)
        object_setattr(self, "by_claim", {} if by_claim is None else by_claim)


#: The answer for every session no organizational layer ever wrote to. Shared,
#: because it is immutable and carries nothing.
_NO_ORG_STATE = OrgSessionState()

#: The most digits an organization id claim can carry: the widest integer key
#: column's. The claim is matched against the session's own entries, never
#: bound, so this only bounds the int() conversion.
_MAX_ORG_ID_DIGITS = len(str(INTEGER_COLUMN_RANGES["BIGINT"][1]))


def _decode_org_state(data: dict[str, object]) -> OrgSessionState:
    """Decode a session's organization keys, or answer that it has none.

    One lookup decides whether any of this runs. ``enrich_session_with_orgs``
    is the only writer of these keys and writes all of them together, so
    ``orgs`` present means an organizational layer built this session and
    ``orgs`` absent means no application installed one.
    """
    raw_orgs = data.get("orgs")
    if raw_orgs is None:
        return _NO_ORG_STATE
    raw_roles = data.get("org_roles")
    raw_perms = data.get("org_permissions")
    entries = membership_entries(raw_orgs) if raw_orgs else ()
    # Built in the same pass that decodes the entries. setdefault, so that when
    # a session somehow carries two entries under one name the first wins —
    # which is the answer a walk of the list gave.
    by_claim: dict[str | int, MembershipEntry] = {}
    for entry in entries:
        by_claim.setdefault(entry.slug, entry)
        by_claim.setdefault(entry.id, entry)
    return OrgSessionState(
        orgs=entries,
        roles=_role_set(raw_roles) if raw_roles else frozenset(),
        permissions=_role_set(raw_perms) if raw_perms else frozenset(),
        by_claim=by_claim,
    )


@dataclass(slots=True)
class SessionUser:
    """Wraps a session dict with the same API as User/AnonymousUser.

    ``SessionAuth`` stores user data as a dict in the session store.
    This class provides a consistent interface so all auth consumers
    can access ``.id``, ``.is_authenticated``, ``.username``, etc.
    without branching on types.

    ``groups`` and ``permissions`` are materialized as ``frozenset[str]``
    at construction time (session JSON stores them as lists). Use these
    directly for O(1) membership checks — never call ``.get("groups")``.

    ``orgs`` is materialized the same way, as a tuple of
    :class:`MembershipEntry` — every organization the user is an active member
    of — but on FIRST READ rather than at construction, and once thereafter.
    Most authenticated requests in most applications never ask: either no
    organizational layer is installed, or the route is not organization-scoped.
    Decoding eagerly charged all of them for the few that do.
    """

    #: A session is a person signed in. A class attribute, so a request pays
    #: nothing for it until a reader asks.
    via: ClassVar[PrincipalVia] = PrincipalVia.SESSION

    _data: dict[str, object]
    groups: frozenset[str] = frozenset()
    permissions: frozenset[str] = frozenset()
    #: Decoded on first read of orgs / org_roles / org_permissions. Never read
    #: directly — go through the three properties, which build it on demand.
    _org: OrgSessionState | None = None

    def __post_init__(self):
        # Materialize groups/permissions from the session dict. SessionUser is a
        # non-frozen slots dataclass — direct assignment to the declared slots is
        # all that is needed here.
        #
        # The container the names arrive in is not part of the answer. A JSON
        # store hands back a list, an in-memory one hands back what was put in,
        # and build_session_data(groups=...) passes a caller's container through
        # untouched — a caller that already read the groups supplies that set
        # itself. Every shape decodes to the same frozenset, so no session can
        # end up silently holding no groups at all because it arrived as a tuple.
        raw_groups = self._data.get("groups")
        if raw_groups:
            self.groups = _role_set(raw_groups)
        raw_perms = self._data.get("permissions")
        if raw_perms:
            self.permissions = _role_set(raw_perms)
        # Organization state is NOT decoded here — see _org_state.

    def _org_state(self) -> OrgSessionState:
        """This session's organization half, decoded on first read.

        Cached on the instance, so the guard chain's several reads per request
        (org_member, then org_role or org_permission) share one decode, exactly
        as they did when it happened at construction. A session user belongs to
        one request, so two threads racing here would both compute the same
        immutable state from the same dict and store one of them.
        """
        state = self._org
        if state is None:
            state = _decode_org_state(self._data)
            self._org = state
        return state

    @property
    def orgs(self) -> tuple[MembershipEntry, ...]:
        """Every organization this user is an active member of."""
        return self._org_state().orgs

    @property
    def org_roles(self) -> frozenset[str]:
        """Role names inside the ACTIVE organization."""
        return self._org_state().roles

    @property
    def org_permissions(self) -> frozenset[str]:
        """Permission codenames effective in the ACTIVE organization."""
        return self._org_state().permissions

    def find_org(self, claim: str) -> MembershipEntry | None:
        """The membership a request's organization claim names, or None.

        ``claim`` is what a selection header or a URL segment carries: a slug,
        or an organization id in decimal. Slugs are tried first, because that
        is what URLs and headers carry in practice and a slug that happens to
        be all digits must not be read as somebody else's organization id.

        The id form is ASCII digits only. ``str.isdigit()`` alone is true for
        characters ``int()`` refuses — superscripts like ``'²'`` and other
        Unicode digit forms — so testing it without the ASCII guard turns a
        hostile header into a ValueError escaping the resolver as a 500
        instead of the intended refusal.

        The id form is also bounded by length before ``int()`` sees it: no
        organization id has more digits than a 64-bit row id, and ``int()`` of
        a longer digit string either raises past the interpreter's digit limit
        or spends time quadratic in the length — both on text a client chose.
        The organizations resolver bounds its claims before calling; every
        other caller is held to the same bound here, where the conversion is.
        """
        by_claim = self._org_state().by_claim
        entry = by_claim.get(claim)
        if entry is not None:
            return entry
        if len(claim) <= _MAX_ORG_ID_DIGITS and claim.isascii() and claim.isdigit():
            return by_claim.get(int(claim))
        return None

    def org_entry(self, org_id: int) -> MembershipEntry | None:
        """The membership for organization ``org_id``, or None if not a member.

        One lookup in the index the session decode already built, whatever
        the number of memberships: the guard chain and ``current_principal``
        ask this on every organization-scoped request, and a walk of the
        membership tuple made a caller in fifty organizations pay fifty
        comparisons to name the last one.

        The index also carries every membership under its slug, and a slug is
        a string, so an id that arrived as a string could find the membership
        whose slug spells it. The entry is therefore accepted only when its id
        IS the id asked for — the question a walk comparing ``entry.id ==
        org_id`` asked, and the only one this method answers.
        """
        entry = self._org_state().by_claim.get(org_id)
        if entry is not None and entry.id == org_id:
            return entry
        return None

    def in_group(self, group_name: str) -> bool:
        """O(1) RBAC group membership check."""
        return group_name in self.groups

    @property
    def org_id(self) -> int | None:
        """The active organization's id, or None when the user has no active
        membership (or the organizations package is not installed)."""
        active = self._data.get("active_org_id")
        return active if isinstance(active, int) else None

    def in_org_role(self, role: str) -> bool:
        """O(1) role check inside the ACTIVE organization."""
        return role in self.org_roles

    def has_org_perm(self, perm: str) -> bool:
        """Permission check inside the ACTIVE organization.

        The organization's materialized permissions union the user's global
        ones, since a global grant applies in every organization. The superuser
        group bypasses, matching :meth:`has_perm`.
        """
        return perm in self.org_permissions or self.has_perm(perm)

    def has_perm(self, perm: str) -> bool:
        """O(1) RBAC permission check. Superuser group grants all."""
        return perm in self.permissions or "superuser" in self.groups

    def has_perms(self, perm_list: list[str]) -> bool:
        return all(self.has_perm(p) for p in perm_list)

    @property
    def id(self) -> int | None:
        return self._data.get("id")

    @property
    def pk(self) -> int | None:
        return self.id

    @property
    def username(self) -> str:
        return str(self._data.get("username", ""))

    @property
    def email(self) -> str:
        return str(self._data.get("email", ""))

    @property
    def first_name(self) -> str:
        return str(self._data.get("first_name", ""))

    @property
    def last_name(self) -> str:
        return str(self._data.get("last_name", ""))

    @property
    def is_active(self) -> bool:
        return bool(self._data.get("is_active", True))

    @property
    def is_staff(self) -> bool:
        return "staff" in self.groups

    @property
    def is_superuser(self) -> bool:
        return "superuser" in self.groups

    @property
    def is_authenticated(self) -> bool:
        # A SessionUser is authenticated by construction: it is only ever created
        # from a session that passed the identity allow-list (_is_user_session),
        # or constructed directly to represent an authenticated principal (which
        # may be authorized purely via groups/permissions, with no numeric id —
        # see test_rbac_guards / test_guard::test_authenticated_pass_no_id).
        # The privilege-escalation vector (an anonymous request planting an
        # identity key via the request.session bridge) is closed at its source by
        # _SessionDict's reserved-key write guard, NOT by second-guessing whether
        # an already-constructed SessionUser "really" has an id here.
        return True

    @property
    def is_anonymous(self) -> bool:
        return False

    @property
    def full_name(self) -> str:
        parts = [self.first_name, self.last_name]
        return " ".join(p for p in parts if p).strip()

    @property
    def last_login(self) -> str | None:
        return self._data.get("last_login")

    @property
    def password_hash(self) -> str:
        return str(self._data.get("password_hash", ""))

    def get(self, key: str, default: object = None) -> object:
        """Dict-like read access for non-standard session keys."""
        return self._data.get(key, default)

    def __contains__(self, key: str) -> bool:
        return key in self._data

    def __getitem__(self, key: str) -> object:
        return self._data[key]

    def model_dump(self) -> dict[str, object]:
        """Return a JSON-serializable dict of user properties."""
        return {
            "id": self.id,
            "username": self.username,
            "email": self.email,
            "is_active": self.is_active,
            "is_staff": self.is_staff,
            "is_superuser": self.is_superuser,
            "is_authenticated": True,
            "org_id": self.org_id,
        }

    def __str__(self) -> str:
        return self.username or f"SessionUser({self.id})"

    def __repr__(self) -> str:
        return f"SessionUser(id={self.id}, username={self.username!r})"


class Permission(TimestampMixin, Model):
    """A single permission (e.g., 'add_product').

    Its codename and model are what every grant of it confers, so renaming or
    deleting one is a change to the policy, and the permission checker is its
    writer: that is where the policy generation is raised in the same
    transaction.
    """

    class Meta:
        table = "hyper_permissions"
        # The name its default permissions were seeded under (the admin slug).
        permission_name = "permissions"
        unique_together = [("codename", "model_name")]
        # Written only by the permission checker.
        write_authority = "hyperdjango.auth.permissions.PermissionChecker"

    id: int = Field(primary_key=True, auto=True)
    codename: str = Field()
    name: str = Field()
    model_name: str = Field()


ORG_ROLE_GROUP_PREFIX = "org:"
"""The namespace every organization-role group is stored under.

An organization role and a platform group are different things that may share
a DISPLAY name — ``admin`` is both the organization template and, in many
deployments, the site administrator's group. They never share a group name: the
organization template is the group ``org:admin``, and the site's ``admin`` stays
exactly what it was. The organization layer shows roles by their catalog name
(its ``role_of_group``); nothing else reads the prefix."""


#: A group's (and a permission rule's) priority when none is given. The
#: platform's priority rule: LOWER is more authoritative, so the default sits
#: mid-scale with room on both sides, as a job's and a task's does.
DEFAULT_GROUP_PRIORITY: Final = 100


class Group(TimestampMixin, Model):
    """A named group/role that aggregates permissions.

    Supports hierarchical inheritance via parent_id: a group inherits all
    permissions from its parent chain (recursive CTE in PostgreSQL).
    priority determines precedence when a user has multiple roles: LOWER is
    more authoritative (the platform's priority rule, as for jobs and tasks).

    Scope: ``tenant_kind`` and ``tenant_id`` both NULL is a global role (site
    staff, shared role templates); both set is a role owned by that tenant —
    the KIND and the id together, because organization 7 and plain tenant 7
    are different tenants (a CHECK holds them NULL together). Names
    are unique per scope, so two tenants may each own a role called "admin"
    while the global "admin" stays a single row. The composite
    ``unique_together`` covers the tenant-owned case; PostgreSQL treats NULLs
    as distinct in a UNIQUE constraint, so the global case is enforced by the
    partial unique index in ``Meta.indexes``.

    Kind: ``org_rank IS NULL`` is a platform group; a non-NULL ``org_rank``
    marks an ORGANIZATION role (the organization layer's role catalog), which is
    granted inside an organization only. The two kinds never share a name: an
    organization role is stored under :data:`ORG_ROLE_GROUP_PREFIX` (the
    ``admin`` template is the group ``org:admin``) and a platform group may not
    carry that prefix — the ``chk_hyper_groups_org_role_namespace`` CHECK holds
    it for every writer — so a site's own ``admin`` group and the organization
    ``admin`` template are two rows, and a name-based check (``Require.role``,
    ``in_group``) can never mistake one for the other. A grant of an
    organization role with no tenant scope grants nothing, and a platform group
    never inherits from an organization role: every scope the permission
    checker resolves leaves both out. The rank decides who inside the
    organization may confer the role.
    """

    class Meta:
        table = "hyper_groups"
        # The name its default permissions were seeded under (the admin slug).
        permission_name = "groups"
        # Role rows are written by the permission checker.
        # (An installed organization layer adds itself as a writer:
        # hyperdjango.write_authority.extend_write_authority.)
        write_authority = "hyperdjango.auth.permissions.PermissionChecker"
        # Every role-tree walk assumes the parent chain ends; the table refuses
        # a write that would close a loop, from any writer (an admin form, an
        # import, a raw UPDATE, two racing re-parents).
        acyclic_parent = "parent_id"
        unique_together = [("name", "tenant_kind", "tenant_id")]
        indexes = [
            Index(
                fields=("name",),
                unique=True,
                where="tenant_id IS NULL",
                name="idx_group_name_global_uniq",
            ),
            # The roles one tenant owns (its purge, its role catalog).
            Index(fields=("tenant_kind", "tenant_id"), name="idx_group_tenant"),
        ]
        constraints = [
            # A scope is a kind AND an id, or neither (the global scope).
            Check(
                "chk_hyper_groups_tenant_pair",
                Q(tenant_kind__isnull=True, tenant_id__isnull=True)
                | Q(tenant_kind__isnull=False, tenant_id__isnull=False),
            ),
            # A group is an organization role exactly when it is stored under
            # the organization namespace. Declared on the table, so an import,
            # an admin form or a hand-written INSERT cannot make a platform
            # group that reads as an organization role by name, or an
            # organization role that reads as a platform group.
            Check(
                "chk_hyper_groups_org_role_namespace",
                (Q(org_rank__isnull=True) & ~Q(name__startswith=ORG_ROLE_GROUP_PREFIX))
                | (
                    Q(org_rank__isnull=False)
                    & Q(name__startswith=ORG_ROLE_GROUP_PREFIX)
                ),
            ),
        ]

    id: int = Field(primary_key=True, auto=True)
    name: str = Field()
    parent_id: int | None = Field(
        default=None, foreign_key="hyper_groups", on_delete="SET NULL"
    )
    priority: int = Field(default=DEFAULT_GROUP_PRIORITY)
    rate_limit_tier: str = Field(default="")
    tenant_kind: TenantKind | None = Field(default=None)
    """WHAT the owning tenant's id names; NULL for a global role, exactly when
    tenant_id is."""
    tenant_id: int | None = Field(default=None, db_type="BIGINT")
    """The tenant that owns the role, in the id space tenant_kind names; None
    for a global role."""
    org_rank: int | None = Field(default=None)


class ObjectPermission(TimestampMixin, Model):
    """Per-object permission grant (user or group can access specific row)."""

    class Meta:
        table = "hyper_object_permissions"
        # The name its default permissions were seeded under (the admin slug).
        permission_name = "object-permissions"
        # Written only by the permission checker.
        write_authority = "hyperdjango.auth.permissions.PermissionChecker"
        indexes = [
            Index(
                fields=("user_id", "object_model", "object_id"),
                name="idx_objperm_user",
            ),
            Index(
                fields=("group_id", "object_model", "object_id"),
                name="idx_objperm_group",
            ),
            # One grant per (holder, permission, object). The holder is a user
            # OR a group, so each half needs its own partial unique index.
            Index(
                fields=("user_id", "permission_id", "object_model", "object_id"),
                unique=True,
                where="user_id IS NOT NULL",
                name="idx_objperm_user_uniq",
            ),
            Index(
                fields=("group_id", "permission_id", "object_model", "object_id"),
                unique=True,
                where="group_id IS NOT NULL",
                name="idx_objperm_group_uniq",
            ),
        ]

    id: int = Field(primary_key=True, auto=True)
    user_id: int | None = Field(default=None, foreign_key=User, on_delete="CASCADE")
    group_id: int | None = Field(default=None, foreign_key=Group, on_delete="CASCADE")
    permission_id: int = Field(foreign_key=Permission, on_delete="CASCADE")
    object_model: str = Field()
    object_id: str = Field()


class PermissionRule(TimestampMixin, Model):
    """Conditional rule attached to a permission (is_owner, time_window, etc.)."""

    class Meta:
        table = "hyper_permission_rules"
        # The name its default permissions were seeded under (the admin slug).
        permission_name = "permission-rules"
        # Written only by the permission checker.
        write_authority = "hyperdjango.auth.permissions.PermissionChecker"
        indexes = [
            Index(fields=("permission_id",), name="idx_rules_perm"),
            Index(fields=("group_id",), name="idx_rules_group"),
        ]

    id: int = Field(primary_key=True, auto=True)
    permission_id: int = Field(foreign_key=Permission, on_delete="CASCADE")
    rule_type: str = Field()
    rule_config: RuleConfig = Field(default_factory=dict)
    group_id: int | None = Field(default=None, foreign_key=Group, on_delete="CASCADE")
    user_id: int | None = Field(default=None, foreign_key=User, on_delete="CASCADE")
    #: Lower is evaluated first (the platform's priority rule).
    priority: int = Field(default=DEFAULT_GROUP_PRIORITY)
    is_deny: bool = Field(default=False)


class FieldAccess(StrEnum):
    """What a field-permission rule lets its holder do with one field.

    A closed set, ranked hidden < readonly < writable. The column is annotated
    with it, so a write of any other spelling (``"Hidden"``, ``"read"``) is
    refused by name instead of stored as a level the evaluator does not rank,
    and the CHECK the annotation derives holds it for every writer.
    """

    HIDDEN = "hidden"
    READONLY = "readonly"
    WRITABLE = "writable"


class FieldPermission(TimestampMixin, Model):
    """Field-level access control (hidden/readonly/writable per field per role)."""

    class Meta:
        table = "hyper_field_permissions"
        # The name its default permissions were seeded under (the admin slug).
        permission_name = "field-permissions"
        # Written only by the permission checker.
        write_authority = "hyperdjango.auth.permissions.PermissionChecker"
        indexes = [
            Index(fields=("model_name", "field_name"), name="idx_fieldperm_model"),
            # One rule per (model, field, holder), holder being a group or a
            # user — the same two-half shape as ObjectPermission.
            Index(
                fields=("model_name", "field_name", "group_id"),
                unique=True,
                where="group_id IS NOT NULL",
                name="idx_fieldperm_group_uniq",
            ),
            Index(
                fields=("model_name", "field_name", "user_id"),
                unique=True,
                where="user_id IS NOT NULL",
                name="idx_fieldperm_user_uniq",
            ),
        ]

    id: int = Field(primary_key=True, auto=True)
    model_name: str = Field()
    field_name: str = Field()
    group_id: int | None = Field(default=None, foreign_key=Group, on_delete="CASCADE")
    user_id: int | None = Field(default=None, foreign_key=User, on_delete="CASCADE")
    access: FieldAccess = Field(default=FieldAccess.HIDDEN)


# ── Junction table models (for admin inline management) ──────────────────


class UserGroup(TimestampMixin, Model):
    """User↔Group membership junction table.

    Scope: ``tenant_kind`` and ``tenant_id`` both NULL is a global membership
    that applies in every tenant; both set grants the role only inside that
    tenant — kind AND id, so a role granted in organization 7 is not held in
    plain tenant 7 —
    so one user can be "admin" in one organization and "viewer" in another.
    The composite ``unique_together`` covers the tenant-scoped case; the global
    case needs the partial unique index in ``Meta.indexes`` because PostgreSQL
    treats NULLs as distinct in a UNIQUE constraint.
    """

    class Meta:
        table = "hyper_user_groups"
        # A membership is a grant, written by the permission checker.
        # (An installed organization layer adds itself as a writer:
        # hyperdjango.write_authority.extend_write_authority.)
        write_authority = "hyperdjango.auth.permissions.PermissionChecker"
        unique_together = [("user_id", "group_id", "tenant_kind", "tenant_id")]
        indexes = [
            Index(
                fields=("user_id", "group_id"),
                unique=True,
                where="tenant_id IS NULL",
                name="idx_usergroup_global_uniq",
            ),
            Index(
                fields=("user_id", "tenant_kind", "tenant_id"),
                name="idx_usergroup_user_tenant",
            ),
            # One tenant's memberships (its roster, its purge).
            Index(fields=("tenant_kind", "tenant_id"), name="idx_usergroup_tenant"),
        ]
        constraints = [
            # A scope is a kind AND an id, or neither (the global scope).
            Check(
                "chk_hyper_user_groups_tenant_pair",
                Q(tenant_kind__isnull=True, tenant_id__isnull=True)
                | Q(tenant_kind__isnull=False, tenant_id__isnull=False),
            ),
        ]

    id: int = Field(primary_key=True, auto=True)
    user_id: int = Field(foreign_key=User, on_delete="CASCADE")
    group_id: int = Field(foreign_key=Group, on_delete="CASCADE")
    tenant_kind: TenantKind | None = Field(default=None)
    """WHAT the scope's id names; NULL for a global membership, exactly when
    tenant_id is."""
    tenant_id: int | None = Field(default=None, db_type="BIGINT")
    """The tenant the membership holds in, in the id space tenant_kind names;
    None for a global membership."""


class UserPermission(TimestampMixin, Model):
    """User↔Permission direct assignment junction table.

    Scope: ``tenant_kind`` and ``tenant_id`` both NULL is a global grant that
    applies in every tenant; both set grants the permission only inside that
    tenant (kind AND id), so one user can hold a permission in one organization and not in
    another. Scoped exactly like :class:`UserGroup`, including the partial
    unique index for the global half — without the scope in the key, a
    second tenant's grant collides with the first and is silently dropped.
    """

    class Meta:
        table = "hyper_user_permissions"
        # Written only by the permission checker.
        write_authority = "hyperdjango.auth.permissions.PermissionChecker"
        unique_together = [("user_id", "permission_id", "tenant_kind", "tenant_id")]
        indexes = [
            Index(
                fields=("user_id", "permission_id"),
                unique=True,
                where="tenant_id IS NULL",
                name="idx_userperm_global_uniq",
            ),
            # One tenant's direct grants (its purge).
            Index(fields=("tenant_kind", "tenant_id"), name="idx_userperm_tenant"),
        ]
        constraints = [
            # A scope is a kind AND an id, or neither (the global scope).
            Check(
                "chk_hyper_user_permissions_tenant_pair",
                Q(tenant_kind__isnull=True, tenant_id__isnull=True)
                | Q(tenant_kind__isnull=False, tenant_id__isnull=False),
            ),
        ]

    id: int = Field(primary_key=True, auto=True)
    user_id: int = Field(foreign_key=User, on_delete="CASCADE")
    permission_id: int = Field(foreign_key=Permission, on_delete="CASCADE")
    tenant_kind: TenantKind | None = Field(default=None)
    """WHAT the scope's id names; NULL for a global grant, exactly when
    tenant_id is."""
    tenant_id: int | None = Field(default=None, db_type="BIGINT")
    """The tenant the grant holds in, in the id space tenant_kind names; None
    for a global grant."""


class GroupPermission(TimestampMixin, Model):
    """Group↔Permission junction table.

    Scoped exactly like :class:`UserPermission`: ``tenant_kind`` and
    ``tenant_id`` both NULL is a global grant, both set binds the permission to
    a single tenant.
    """

    class Meta:
        table = "hyper_group_permissions"
        # Written only by the permission checker.
        write_authority = "hyperdjango.auth.permissions.PermissionChecker"
        unique_together = [("group_id", "permission_id", "tenant_kind", "tenant_id")]
        indexes = [
            Index(
                fields=("group_id", "permission_id"),
                unique=True,
                where="tenant_id IS NULL",
                name="idx_groupperm_global_uniq",
            ),
            # One tenant's group grants (its purge).
            Index(fields=("tenant_kind", "tenant_id"), name="idx_groupperm_tenant"),
        ]
        constraints = [
            # A scope is a kind AND an id, or neither (the global scope).
            Check(
                "chk_hyper_group_permissions_tenant_pair",
                Q(tenant_kind__isnull=True, tenant_id__isnull=True)
                | Q(tenant_kind__isnull=False, tenant_id__isnull=False),
            ),
        ]

    id: int = Field(primary_key=True, auto=True)
    group_id: int = Field(foreign_key=Group, on_delete="CASCADE")
    permission_id: int = Field(foreign_key=Permission, on_delete="CASCADE")
    tenant_kind: TenantKind | None = Field(default=None)
    """WHAT the scope's id names; NULL for a global grant, exactly when
    tenant_id is."""
    tenant_id: int | None = Field(default=None, db_type="BIGINT")
    """The tenant the grant holds in, in the id space tenant_kind names; None
    for a global grant."""


# ── RBAC table management ────────────────────────────────────────────────
# All DDL comes from the Model definitions above via provision_tables().
# No raw CREATE TABLE SQL. Models are the single source of truth.

# FK-safe creation order (parents before children)
RBAC_MODELS: list[type] = [
    User,
    Permission,
    Group,
    UserGroup,
    UserPermission,
    GroupPermission,
    ObjectPermission,
    PermissionRule,
    FieldPermission,
    # The platform's one trail of who did what (hyperdjango.audit): every
    # authorization change the permission checker makes and every admin
    # add/change/delete is an event in it. Not an RBAC table, but provisioned
    # with them: this is the one provisioning call the seeds and the
    # permission checker already make.
    ActivityEvent,
    # The policy generation a policy write raises in its own transaction.
    AuthGeneration,
]


async def ensure_rbac_tables(db=None) -> None:
    """Create all RBAC tables, and their indexes, from the Model definitions.

    Creating a table and repairing one are different problems.
    ``CREATE TABLE IF NOT EXISTS`` builds a table that is not there yet; where
    the table already exists it does nothing at all — including nothing about
    a table created by an OLDER version of the model. A database in service
    since before ``TimestampMixin`` reached :class:`Permission` therefore keeps
    a ``hyper_permissions`` with no ``created_at``, and every RBAC write naming
    that column fails on precisely the databases that have been running the
    longest, while one created this morning is fine; and an index over a
    column added since (``hyper_groups``' tenant partials) is refused outright.

    So :func:`~hyperdjango.migrations.provision_tables` creates the missing
    tables whole, runs the migration system's own additive diff over the ones
    that exist — the columns, indexes and constraints the model declares and
    the table lacks, with the model's own type, nullability and default — and
    only then their remaining statements. It never drops, never retypes, and
    never invents a value for an existing row. Being the same diff
    ``makemigrations`` uses is the point — a repaired table and a freshly
    created one end up the same shape. On a healthy database it introspects,
    finds nothing missing, and issues no DDL.
    """
    if db is None:
        db = get_db()
    await provision_tables(db, RBAC_MODELS)


async def drop_rbac_tables(db=None) -> None:
    """Drop all RBAC tables in FK-safe order (children before parents)."""
    if db is None:
        db = get_db()
    for model_cls in reversed(RBAC_MODELS):
        table = model_cls._meta.table
        await db.execute(f"DROP TABLE IF EXISTS {table} CASCADE")


def ensure_rbac_tables_sync(cursor) -> None:
    """Sync version for Django test compatibility.

    Uses generate_ddl_for_model() — same single source of truth as the
    async version. No duplicated DDL logic.
    """
    for model_cls in RBAC_MODELS:
        for sql in generate_ddl_for_model(model_cls):
            cursor.execute(sql)


def drop_rbac_tables_sync(cursor) -> None:
    """Sync drop for Django test compatibility."""
    for model_cls in reversed(RBAC_MODELS):
        table = model_cls._meta.table
        cursor.execute(f"DROP TABLE IF EXISTS {table} CASCADE")


# What an authenticated request builds and reads. `SessionUser` wraps the
# session dict on every request that carries one; `AnonymousUser` answers every
# request that does not, and both are type-tested by guards and templates
# reaching for `.is_authenticated`. `OrgSessionState` and `MembershipEntry` are
# the organizational half, decoded on first read of a session that has one.
# `User` and the RBAC models are pinned by the model metaclass already.
for _auth_class in (
    SessionUser,
    AnonymousUser,
    OrgSessionState,
    MembershipEntry,
    PrincipalVia,
):
    pin_class(_auth_class)

del _auth_class

# Each principal type answers ``via`` with one of these members, read off the
# class by whichever request asks: pinned, so the read takes no shared count.
for _via in PrincipalVia:
    immortal(_via)

del _via
