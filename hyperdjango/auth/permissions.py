"""
Permission checking for HyperApp standalone auth.

Hierarchical RBAC with 4 levels of access control:
1. Model-level permissions (flat)
2. Role hierarchy (groups inherit parent permissions via recursive CTE)
3. Object-level permissions (per-row access control)
4. Conditional rules (is_owner, time_window, ip_range, field_match, custom)
5. Field-level permissions (hidden/readonly/writable per field per role)

Caches per-user per-request. Superuser bypasses all checks.

Usage:
    from hyperdjango.auth.permissions import PermissionChecker, register_rule_type

    checker = PermissionChecker(db)
    await checker.ensure_tables()

    # Model-level (unchanged from flat RBAC)
    if await checker.has_perm(user, "add_product"):
        ...

    # Role hierarchy: admin inherits editor inherits viewer
    admin = await checker.create_group("admin", parent_id=editor.id)

    # Object-level: user can edit specific post
    await checker.grant_object_perm(user_id=1, codename="change_post", model_name="post", object_id="42")
    if await checker.has_object_perm(user, "change_post", "post", "42"):
        ...

    # Conditional rules
    await checker.add_rule(perm_id, "is_owner", {"owner_field": "user_id"}, group_id=editor_id)
    if await checker.has_perm_with_rules(user, "change_post", "post", obj=post, request=request):
        ...

    # Field-level
    await checker.set_field_access("employee", "salary", group_id=viewer_id, access="hidden")
    fields = await checker.get_field_access(user, "employee")
    filtered = await checker.filter_fields(user, "employee", data, mode="read")
"""

import asyncio
import inspect
import ipaddress
import threading
import time
from collections.abc import Callable, Hashable
from dataclasses import dataclass, field
from types import EllipsisType
from typing import ClassVar, Protocol

# The native UTC clock: the same aware datetime, without libc's process-global
# calendar mutex. Every wall-clock read here goes through it, including
# `_eval_time_window`, which reads it in the rule's named zone through
# `civil.local_reading` (the one zone reading that names its instant).
from hyperdjango._hyperdjango_native import _time_utc_datetime as _utc_now
from hyperdjango.audit import (
    SYSTEM_ACTOR,
    ActivityRecord,
    Actor,
    EntityRef,
    record_activities,
    record_activity,
)
from hyperdjango.auth.passwords import (
    hash_password,
    needs_rehash,
    verify_password,
)
from hyperdjango.auth.user import (
    DEFAULT_GROUP_PRIORITY,
    CustomRuleConfig,
    FieldAccess,
    FieldMatchConfig,
    FieldPermission,
    Group,
    GroupPermission,
    IpRangeConfig,
    IsOwnerConfig,
    ObjectPermission,
    Permission,
    PermissionRule,
    RuleConfig,
    SessionUser,
    TimeWindowConfig,
    User,
    UserGroup,
    UserPermission,
    ensure_rbac_tables,
    normalize_email,
    normalize_username,
    rule_config_from_json,
    rule_config_to_dict,
    rule_config_to_json,
)
from hyperdjango.auth.validators import PasswordSubject, random_password
from hyperdjango.civil import local_reading, zone_info
from hyperdjango.conf import get_setting
from hyperdjango.db.pgzig_connection import (
    HIERARCHY_CYCLE_SQLSTATE,
    HIERARCHY_DEPTH_SQLSTATE,
    DatabaseError,
    HierarchyCycleError,
    HierarchyDepthError,
)
from hyperdjango.enums import StrEnum
from hyperdjango.expressions import Q
from hyperdjango.extensions import Registry, require_sync_callable
from hyperdjango.generations import raise_named_generation, read_named_generation
from hyperdjango.hierarchy import HIERARCHY_MAX_DEPTH
from hyperdjango.immortal import immortal
from hyperdjango.logging import logger
from hyperdjango.models import Model, acyclic_guard
from hyperdjango.native import _tls_get, _tls_set
from hyperdjango.query import QuerySet
from hyperdjango.request import Request
from hyperdjango.tenancy import (
    TenantKey,
    TenantKind,
    active_tenant_key,
    tenant_context,
    tenant_key_params,
)
from hyperdjango.threadstate import thread_slot
from hyperdjango.types import JSONValue, PermissionObjDict, RuleConfigDict, UserID
from hyperdjango.write_authority import authority_objects

# The name every group-hierarchy refusal carries as its constraint — the table's
# no-self-parent CHECK, whether the table's guard or the checker refused.
_GROUP_HIERARCHY_CONSTRAINT: str = acyclic_guard(Group).check.name

# A group and its ancestors, nearest first, bounded like every role tree: the
# walk ends at the first repeated group (marked ``is_cycle``) and at the
# hierarchy bound, so a loop reads as a refusal rather than a query that runs
# until the statement timeout.
_GROUP_ANCESTORS_SQL = (
    "WITH RECURSIVE ancestors(id, parent_id, depth) AS ("
    "  SELECT id, parent_id, 0 FROM hyper_groups WHERE id = $1 "
    "  UNION ALL "
    "  SELECT g.id, g.parent_id, a.depth + 1 FROM hyper_groups g "
    "  JOIN ancestors a ON g.id = a.parent_id "
    f"  WHERE a.depth < {HIERARCHY_MAX_DEPTH - 1}"
    ") CYCLE id SET is_cycle USING cycle_path "
    "SELECT id, parent_id, is_cycle FROM ancestors ORDER BY depth"
)

# Type for permission-checked objects: Model instances or plain dicts.
# getattr is used because the checked field name (e.g. owner_field) is dynamic
# and varies per rule config — this is genuine meta-programming, not guessing.
PermissionObj = Model | PermissionObjDict

_DEFAULT_ACTIONS = frozenset({"add", "change", "delete", "view"})


def model_perm_name(model: type) -> str:
    """The name a model's default permissions are scoped by: its declared
    ``Meta.permission_name``, else the class name lowercased (``Book`` →
    ``book``).

    The one naming rule for ``add_`` / ``change_`` / ``delete_`` / ``view_``
    permissions, read by HyperAdmin and the REST ``ModelPermission`` alike.
    The admin read it from the URL slug a panel registered the model under and
    REST from the table name, so a group granted ``change_book`` could edit a
    book in the admin and was refused the same edit over REST, and a model
    registered under another slug was checked under another name. A model
    whose permissions were seeded under another name (the auth models:
    ``users``, ``groups`` …) declares it.

    Resolved once, when the table's owning class is built
    (``TableMeta.permission_name``): a proxy or single-table child carries its
    owner's, so the rows of one table answer to one name whichever class reads
    them.
    """
    name = model._meta.permission_name
    if name is None:
        raise TypeError(
            f"{model.__name__} is abstract: it has no rows, so no permissions"
        )
    return name


def model_perm_codename(model: type, action: str) -> str:
    """``<action>_<model_perm_name>`` — e.g. ``change_book``."""
    return f"{action}_{model_perm_name(model)}"


_HIDDEN_LEVELS = frozenset({"hidden", "readonly"})

# The two site-wide roles that also have a denormalized column on hyper_users,
# and which column each one projects onto. The ROLE is the authority — it is
# what SessionUser.is_staff / is_superuser are derived from, and therefore what
# every guard, REST permission and template flag reads — and the column is the
# hot-path read the admin's login gate and list display use.
# PermissionChecker.set_global_role writes both, so they cannot disagree.
GLOBAL_ROLE_COLUMNS: frozendict[str, str] = frozendict(
    {
        "staff": "is_staff",
        "superuser": "is_superuser",
    }
)

# Memo kinds. The checker memoizes per (kind, user primary key, scope) on
# ITSELF rather than on the user object, so any actor shape works — a User
# model, a slotted SessionUser, the admin's identity adapter — and a memo can
# never outlive the checker that computed it.
_MEMO_PERMS = "perms"
_MEMO_ROLE_TREE = "role_tree"
_MEMO_RULES = "rules"
_MEMO_FIELD_ACCESS = "field_access"

# A grant of an ORGANIZATION role — a group carrying ``org_rank``, stored under
# the ``org:`` namespace — means something only inside an organization. Held
# with no tenant scope it grants nothing: a site-wide grant counting as the
# template would make its holder an administrator of each organization they
# join, with the organization's own permissions. Every role-tree seed below
# excludes such grants, so the rule holds whichever path wrote the row — the
# checker's own verbs refuse to write one, but an import, a bulk admin action or
# a hand-written statement cannot give it force.
_ORG_ROLE_IDS = "SELECT id FROM hyper_groups WHERE org_rank IS NOT NULL"
# One step up a role tree. A platform group never inherits from an organization
# role: walking from a platform group stops at an organization-role parent, so
# a site-wide role parented (by an import, an admin form or a raw UPDATE) under
# an organization template does not carry that template's permissions into the
# site-wide scope, nor into an organization the grant was never made in. The
# checker refuses to write such an edge (``set_group_parent``/``create_group``);
# this is what makes one that exists anyway grant nothing. An organization role
# may still inherit from anything — another organization role, or a platform
# group whose permissions an application wants its members to carry inside the
# organization.
#
# The step also stops at the platform's hierarchy bound. ``hyper_groups`` is a
# declared hierarchy (``Meta.acyclic_parent``) whose guard refuses a parent loop
# and a chain past that bound from any writer; the bound here, with the CYCLE
# clause of every role tree (:func:`_role_tree`), is what keeps a loop that got
# in anyway — written before the guard, or with triggers off — from walking
# until the statement timeout for every member of every group under it.
_ROLE_TREE_STEP = (
    "SELECT g.parent_id, rt.depth + 1 FROM hyper_groups g "
    "JOIN role_tree rt ON g.id = rt.id "
    "JOIN hyper_groups parent ON parent.id = g.parent_id "
    "WHERE (g.org_rank IS NOT NULL OR parent.org_rank IS NULL) "
    f"AND rt.depth < {HIERARCHY_MAX_DEPTH - 1}"
)
# The seed of a role tree under a tenant context: that tenant's grants — kind
# ($2) AND id ($3), since organization 7 and plain tenant 7 are different
# tenants — plus the user's site-wide grants of groups that are not
# organization roles.
_SCOPED_GRANT_SEED = (
    "AND ((tenant_kind = $2::text AND tenant_id = $3::bigint) "
    f"OR (tenant_id IS NULL AND group_id NOT IN ({_ORG_ROLE_IDS})))"
)
# The seed with no tenant context: site-wide grants of platform groups only.
_GLOBAL_GRANT_SEED = f"AND tenant_id IS NULL AND group_id NOT IN ({_ORG_ROLE_IDS})"


def _role_tree(seed_scope: str) -> str:
    """The ``WITH RECURSIVE role_tree(id, depth)`` clause for user ``$1``.

    Seeded from the user's grants in ``seed_scope``, walked up by
    :data:`_ROLE_TREE_STEP`. ``CYCLE`` ends the walk at the first group already
    on its path (that row is marked ``is_cycle`` and repeats a group already
    in the tree, so reading ``id`` needs no filter), and the step's depth
    predicate ends it at the hierarchy bound: the walk always terminates, over
    any data.
    """
    return (
        "WITH RECURSIVE role_tree(id, depth) AS ("
        f"  SELECT group_id, 0 FROM hyper_user_groups WHERE user_id = $1 {seed_scope} "
        "  UNION ALL "
        f"  {_ROLE_TREE_STEP}"
        ") CYCLE id SET is_cycle USING cycle_path "
    )


# The two role trees every permission read uses, built once and pinned: each
# is read on every uncached permission check, from every worker thread.
_SCOPED_ROLE_TREE: str = immortal(_role_tree(_SCOPED_GRANT_SEED))
_GLOBAL_ROLE_TREE: str = immortal(_role_tree(_GLOBAL_GRANT_SEED))


class OrgRoleScopeError(ValueError):
    """An organization role was granted with no organization scope.

    Such a grant would grant nothing (see ``Group.org_rank``), so writing one is
    refused rather than recorded as a grant that silently does not work.
    """


class GroupKindError(ValueError):
    """A group hierarchy edge would let a platform group inherit from an
    organization role.

    A platform group is granted site-wide; an organization role's permissions
    belong inside an organization. A platform group under an organization role
    would carry that role's permissions everywhere its own grants reach, so the
    edge is refused rather than recorded (and the role-tree walk ignores one
    that exists anyway).
    """


def _grant_counts(scope: TenantKey | None, group: Group | None) -> bool:
    """Whether one loaded ``UserGroup`` row counts — the Python twin of the
    role-tree seeds: a site-wide grant of an organization role never does."""
    if group is None:
        return False
    return scope is not None or group.org_rank is None


def _is_pk(value: object) -> bool:
    """True when ``value`` is already a primary key rather than a user object.

    Primary keys in this codebase are integers or UUID-like strings; a user
    object is neither.
    """
    return isinstance(value, int | str)


def _active_scope() -> TenantKey | None:
    """The grant scope of the active context — its tenant's kind AND id — or
    None (the global scope) when no context is set.

    Every role/permission query that can be scoped reads its tenant through
    this one accessor so "which rows are in scope" has a single answer. The
    kind is part of it because the id alone names no tenant: a grant made in
    organization 7 must not hold in plain tenant 7, nor a cached answer for
    one be served for the other.
    """
    return active_tenant_key()


def _scope_q(scope: TenantKey | None) -> Q:
    """The ORM predicate matching rows granted in exactly ``scope``."""
    if scope is None:
        return Q(tenant_kind=None, tenant_id=None)
    return Q(tenant_kind=scope.kind, tenant_id=scope.tenant_id)


def _row_scope(
    row: Group | UserGroup | UserPermission | GroupPermission,
) -> TenantKey | None:
    """The scope a loaded RBAC row is granted in (or, for a group, owned by)."""
    return TenantKey.stored(row.tenant_kind, row.tenant_id)


def _scope_columns(scope: TenantKey | None) -> dict[str, TenantKind | int | None]:
    """The ``tenant_kind`` / ``tenant_id`` values a row granted in ``scope``
    is written with — both None for the global scope."""
    if scope is None:
        return {"tenant_kind": None, "tenant_id": None}
    return {"tenant_kind": scope.kind, "tenant_id": scope.tenant_id}


def _scope_detail(scope: TenantKey | None) -> dict[str, str | int | None]:
    """The scope as an audit row's detail names it: kind value and id."""
    kind, tenant_id = tenant_key_params(scope)
    return {"tenant_kind": kind, "tenant_id": tenant_id}


def _is_superuser(user: User | SessionUser) -> bool:
    """Check if a user is a superuser.

    SessionUser: checks ``user.groups`` frozenset via ``in_group()``.
    User (DB model): checks ``is_superuser`` column property.
    """
    if isinstance(user, SessionUser):
        return user.in_group("superuser")
    return user.is_superuser


def _user_pk(user) -> object | None:
    """Resolve a user object's primary key across the heterogeneous user shapes
    the checker accepts.

    ``user`` is deliberately untyped: callers pass a ``User`` model (has both
    ``.id`` and ``.pk``), a ``SessionUser`` (both, as properties), an
    ``AnonymousUser`` (both, ``None``), or an admin ``UserProxy`` built from a
    raw DB dict which may expose ``.id`` but NOT ``.pk``. The ``.pk`` fallback
    and the ``None`` default are load-bearing for that last case, so reflection
    is genuinely required here.
    """
    # dynamic-attr: user identity spans heterogeneous shapes (Model, SessionUser, AnonymousUser, admin UserProxy) where .pk is not universally present — id→pk fallback with a None default is genuine reflection
    return getattr(user, "id", None) or getattr(user, "pk", None)


def permission_forms(qualified: set[str] | frozenset[str]) -> list[str]:
    """Both the ``model.codename`` and bare ``codename`` forms, sorted.

    The one rule every materialized permission set is built by — a session's,
    an organization membership's, a user-owned API key's — so a permission is
    matched the same way whichever principal carries it: a bare codename
    matches any model granting it (the any-model semantics
    ``PermissionChecker.has_perm`` applies to an unscoped codename), and a
    qualified one scopes to its model.
    """
    names: set[str] = set(qualified)
    for perm in qualified:
        _, sep, bare = perm.partition(".")
        if sep:
            names.add(bare)
    return sorted(names)


class LoginField(StrEnum):
    """What the name a person signs in with is matched against."""

    USERNAME = "username"
    EMAIL = "email"
    USERNAME_OR_EMAIL = "username_or_email"


def _credential_owner(candidates: list[User], name: str, by: LoginField) -> User | None:
    """The one account ``candidates`` (active accounts matching the login)
    name, or None when they name nobody or more than one.

    A username is unique, so a username match is the answer whenever the login
    is allowed to be one. An email address is not unique on ``hyper_users``:
    an address two accounts share signs in as neither, since picking one would
    let whoever registered the address second sign in as the first.
    """
    if by is not LoginField.EMAIL:
        for user in candidates:
            if user.username == name:
                return user
        if by is LoginField.USERNAME:
            return None
    by_address = (
        candidates
        if by is LoginField.EMAIL
        else [user for user in candidates if user.username != name]
    )
    return by_address[0] if len(by_address) == 1 else None


# Pre-computed dummy hash for constant-time user enumeration prevention
_DUMMY_HASH = hash_password("dummy-password-for-timing-normalization")

# ── Rule evaluator registry ──────────────────────────────────────────────────
#
# The five built-in rule types are SEEDED into this registry at the bottom of
# the module rather than being an if/elif chain the registry is consulted ahead
# of. That is what makes a built-in name "already bound", which is the whole
# point: `is_owner`, `time_window`, `ip_range`, `field_match` and above all
# `custom` are exactly the names an author writing their own variant reaches
# for, and the registry used to let one of them replace object-ownership
# checking process-wide, for every model, with no error and no log line.
_RULE_EVALUATORS: Registry[str, Callable] = Registry(
    subject="rule type", call="register_rule_type"
)


def register_rule_type(name: str, evaluator: Callable, *, replace: bool = False):
    """Register a custom rule evaluator.

    Evaluator signature: ``def eval(user, obj, request, config) -> bool``,
    sync or async; the result is awaited if it is a coroutine.

    Duplicate policy: registering the same evaluator again under the same name
    is a no-op, and registering a different one under a bound name — including
    any of the five built-in rule types — raises unless ``replace=True`` says
    the caller meant to take that name over for the whole process.
    """
    _RULE_EVALUATORS.register(name, evaluator, replace=replace)


def registered_rule_types() -> list[str]:
    """Every rule type a permission rule may name, sorted.

    ``rule_type`` is keyed by this registry rather than by a closed enum: an
    application adds its own types with :func:`register_rule_type`, and a
    rule naming a type nobody registered is refused by name where rules are
    written (``add_rule``, the policy import). Forms offer this list.
    """
    return sorted(_RULE_EVALUATORS.snapshot())


# ── Custom rule evaluators ───────────────────────────────────────────────────
#
# A ``custom`` rule names its evaluator by ``module`` and ``function`` — data an
# admin form writes. The evaluator is looked up in this registry by that pair and
# never imported from it: importing a module named in a database row runs the
# import-time code of any module on the path that an admin (or anyone who can
# write the rules table) chooses. An application registers the functions its
# custom rules may name; a rule naming anything else is INAPPLICABLE, so a deny
# rule of that kind keeps denying and an allow rule grants nothing.
_CUSTOM_RULE_EVALUATORS: Registry[str, Callable] = Registry(
    subject="custom rule evaluator", call="register_custom_rule"
)


def _custom_rule_key(module: str, function: str) -> str:
    return f"{module}:{function}"


def register_custom_rule(evaluator: Callable, *, replace: bool = False) -> Callable:
    """Allow ``custom`` rules to call ``evaluator``. Usable as a decorator.

    A rule reaches it with ``CustomRuleConfig(module=evaluator.__module__,
    function=evaluator.__qualname__)`` — the same two names such a rule has
    always carried. Signature and sync/async as :func:`register_rule_type`.
    """
    _CUSTOM_RULE_EVALUATORS.register(
        _custom_rule_key(evaluator.__module__, evaluator.__qualname__),
        evaluator,
        replace=replace,
    )
    return evaluator


# Access level ordering for field permissions (higher = more permissive)
_ACCESS_RANK = frozendict(
    {
        FieldAccess.HIDDEN.value: 0,
        FieldAccess.READONLY.value: 1,
        FieldAccess.WRITABLE.value: 2,
    }
)


# ── Live session invalidation on RBAC change ─────────────────────────────────
#
# RBAC state (group membership, is_staff/is_superuser, permissions,
# field_access) is snapshotted into the session at ``build_session_data()``
# time; request guards read the frozen session with NO DB re-check. Without an
# explicit signal, revoking a user's superuser/staff group leaves their EXISTING
# sessions fully privileged until natural expiry (24h) or logout. The RBAC
# mutation paths below emit a signal so the change takes effect on the very
# next request.
#
# There are TWO such signals, and a session is stamped with both:
#
# - a per-user "auth epoch", raised by a write that changes what ONE user may
#   do (their memberships, their direct grants, their account);
# - the aggregate "policy generation", raised ONCE by a write that changes the
#   policy itself (a permission granted to or revoked from a group, a group
#   re-parented, a group's field access, an imported policy). Everyone holding
#   the group — or everyone — is affected, and raising each of their epochs
#   would be a write per member for a change that is one row.
#
# Login stamps both into the session and every request compares both stamps to
# the live values (:func:`stale_authorization_stamp`); a mismatch means the
# authorization set frozen into that session is no longer the true one, and the
# session is re-materialized from the database before the request is served.
#
# The policy generation is a row in ``hyper_auth_generations`` raised by the
# policy write's OWN transaction (:func:`bump_policy_generation`), so a write
# that rolls back announces nothing, and the value is published to this process
# only after COMMIT — a request that sees the new number can only rebuild from
# the committed rows.
#
# The counters have to live where the sessions live. Held in one process's
# memory, a change made by process A is invisible to B, and B keeps serving the
# set it froze — indefinitely, since nothing else will ever tell it. So the
# authority follows the session store, exactly as the query cache's table
# versions follow the cache backend: a store that declares itself
# ``is_process_shared`` keeps the epochs in itself and reads the generation
# row, both read back with a short local reuse window
# (``AUTH_EPOCH_LOCAL_TTL_SECONDS``); a process-local store keeps the map in this
# process, where it is already complete.
#
# Ending a session is a DIFFERENT act, and ``end_user_sessions()`` is what
# performs it: logout, a password change, an operator revoking access. It fires
# every registered session-invalidation hook so each store drops the user's
# rows. An authorization change must not take that path — see
# ``invalidate_user_sessions``.

#: The aggregate generation every session compares.
POLICY_GENERATION = "rbac"

#: The session keys the authorization stamp is written under. Every surface
#: that keeps a session — SessionAuth, the admin panel — stamps and compares
#: these two, through :func:`current_authorization_stamp` and
#: :func:`stale_authorization_stamp`.
AUTH_EPOCH_SESSION_KEY = "_auth_epoch"
POLICY_GENERATION_SESSION_KEY = "_policy_generation"

# ── Organization generations ─────────────────────────────────────────────
#
# A change to ONE organization — taken out of service, suspended, renamed, one
# of its own roles given different permissions — reaches exactly the sessions
# that carry that organization, and no other. Raising the policy generation
# for it rebuilt every live session on the platform once per change, which on
# a platform of many organizations is a rebuild storm for an event that
# concerns a handful of members.
#
# So each organization has its own generation, a row ``org:<id>`` in the same
# table as the policy generation, raised by the change's own transaction and
# published after COMMIT exactly like it. A session stamps the SUM of the
# generations of every organization it carries (its ``orgs`` entries, the
# active one always among them) under ``_org_generation``; each counter only
# moves forward, so the sum moves exactly when one of them does, and every
# request compares it with the live sum over the same entries.
#
# Every organization bump also raises one shared counter, ``org-changes``, and
# records its new value on the organization's row as ``seq``. The counter's row
# lock is held to COMMIT, so rows commit in ``seq`` order, and a process that
# serves sessions from a shared store reads exactly the rows past the last
# counter value it saw — once per reuse window, in the same statement that
# reads the policy generation.

#: The name prefix of an organization's generation row.
ORG_GENERATION_PREFIX = "org:"
#: The counter every organization bump raises; its value orders the rows.
ORG_CHANGES = "org-changes"
#: The session key the organizations' stamp is written under.
ORG_GENERATION_SESSION_KEY = "_org_generation"
#: The session key the organization layer materializes memberships under.
_ORGS_SESSION_KEY = "orgs"

# One statement: raise the counter (its row lock orders every organization
# writer to COMMIT), then raise the organization's own row and record the
# counter value on it. RETURNING hands back the organization's new value.
_BUMP_ORG_GENERATION_SQL = (
    "WITH tick AS ("
    "INSERT INTO hyper_auth_generations (name, value, seq, created_at, updated_at) "
    "VALUES ($1, 1, 0, NOW(), NOW()) "
    "ON CONFLICT (name) DO UPDATE SET "
    "value = hyper_auth_generations.value + 1, updated_at = NOW() "
    "RETURNING value) "
    "INSERT INTO hyper_auth_generations (name, value, seq, created_at, updated_at) "
    "SELECT $2, 1, tick.value, NOW(), NOW() FROM tick "
    "ON CONFLICT (name) DO UPDATE SET "
    "value = hyper_auth_generations.value + 1, seq = EXCLUDED.seq, "
    "updated_at = NOW() "
    "RETURNING value"
)

#: What a process serving sessions from a shared store reads per reuse window:
#: the policy generation, the organization counter, every organization row
#: raised past the counter value it last saw (``$3``; negative on the first
#: read, which takes the counter as its starting point), and any organization
#: rows it names outright (``$4``) because a session carries one it has never
#: read. The organization id comes back as a number, so nothing parses a name.
READ_GENERATION_CHANGES_SQL = (
    "SELECT name, value, "
    "CASE WHEN name LIKE 'org:%' THEN substr(name, 5)::bigint END AS org_id "
    "FROM hyper_auth_generations "
    "WHERE name = $1 OR name = $2 OR ($3 >= 0 AND seq > $3) "
    "OR name = ANY($4::text[])"
)


@dataclass(frozen=True, slots=True)
class GenerationChanges:
    """One read of the shared generations: what moved since the last one.

    ``policy`` is the policy generation, ``org_seq`` the organization counter
    the read saw (every organization row raised at or below it is included or
    was already read), and ``orgs`` the organization generations it returned.
    """

    policy: int
    org_seq: int
    orgs: dict[int, int]


def generation_changes(rows: list[dict[str, str | int | None]]) -> GenerationChanges:
    """Fold the rows of :data:`READ_GENERATION_CHANGES_SQL` into one answer."""
    policy = 0
    org_seq = 0
    orgs: dict[int, int] = {}
    for row in rows:
        name = row["name"]
        value = row["value"]
        if name == POLICY_GENERATION:
            policy = value
        elif name == ORG_CHANGES:
            org_seq = value
        elif row["org_id"] is not None:
            orgs[row["org_id"]] = value
    return GenerationChanges(policy=policy, org_seq=org_seq, orgs=orgs)


@dataclass(slots=True)
class _OrgGenerationBook:
    """Which organization generations this process has adopted, and when.

    ``values`` is the table every request reads, and is pinned together with
    every key and value put in it, so the per-request compare touches no
    shared reference count. ``adopted`` records, per organization, the
    adoption number at which its value last CHANGED; a session being built
    compares it with the number it read before loading its rows (see
    :func:`_org_stamp`). Both only ever move forward.
    """

    values: dict[int, int]
    adopted: dict[int, int] = field(default_factory=dict)
    seq: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def adopt(self, found: dict[int, int]) -> None:
        """Take on committed organization generations. Forward only.

        An organization this process had never read is recorded even at 0,
        which is what makes it KNOWN to a shared authority (an absent entry is
        one it still has to read). Only a value that differs from what a sum
        would already have used for it counts as a change.
        """
        if not found:
            return
        with self.lock:
            values = self.values
            for org_id, value in found.items():
                current = values.get(org_id)
                if current is not None and value <= current:
                    continue
                if value != (0 if current is None else current):
                    self.seq += 1
                    self.adopted[org_id] = self.seq
                # Pinned: this table is read by every request that carries an
                # organization, and an ordinary key or value in it would be a
                # reference count every serving thread writes.
                values[immortal(org_id)] = immortal(value)


# The process's adopted organization generations, by organization id. Pinned
# with every key and value put in it: the request path reads it once per
# organization a session carries. Keyed by the int the session hands over,
# since a string key would be one allocation per entry per request.
_org_generations: dict[int, int] = immortal({})
# The book that writes it. Pinned too: the request path loads it by name.
_org_book: _OrgGenerationBook = immortal(_OrgGenerationBook(values=_org_generations))


def _org_generation_sum(orgs: list[dict[str, object]]) -> int:
    """The live stamp for a session's organizations: their generations summed.

    ``orgs`` is the session's materialized membership list as the store hands
    it back. An entry without an integer id authorizes nothing (the decoder
    drops it) and counts nothing here.
    """
    table = _org_book.values
    total = 0
    for entry in orgs:
        org_id = entry.get("id")
        if type(org_id) is int:
            total += table.get(org_id, 0)
    return total


def _org_ids_unknown(orgs: list[dict[str, object]]) -> tuple[int, ...]:
    """The organizations in ``orgs`` this process has never read a value for."""
    table = _org_book.values
    return tuple(
        entry["id"]
        for entry in orgs
        if type(entry.get("id")) is int and entry["id"] not in table
    )


def _org_stamp(orgs: list[dict[str, object]], adopted_before: int) -> int:
    """The organizations' stamp for a session whose rows were read after
    adoption number ``adopted_before``.

    A value adopted AFTER that point may describe a change the rows did not
    see; stamping it would record the session as current with a change it
    does not hold, and nothing would ever rebuild it. Such a session is
    stamped ``-1``, which no live sum equals, so its next request rebuilds it
    once — the safe direction, as with every other stamp read too early.
    """
    book = _org_book
    with book.lock:
        for entry in orgs:
            org_id = entry.get("id")
            if type(org_id) is int and book.adopted.get(org_id, 0) > adopted_before:
                return -1
    return _org_generation_sum(orgs)


def org_generation(org_id: int) -> int:
    """The generation this process has adopted for one organization."""
    return _org_book.values.get(org_id, 0)


def publish_org_generation(org_id: int, value: int) -> None:
    """Adopt a committed organization generation in this process. Forward only.

    What :func:`bump_org_generation` calls after COMMIT; public for a test or a
    process told of another's write out of band.
    """
    _org_book.adopt({org_id: value})


class AuthEpochStore(Protocol):
    """What an epoch authority needs from a process-shared session store.

    ``is_process_shared`` is part of the contract rather than something
    inferred from a class, for the same reason it is on a cache backend: it is
    the store, not the platform, that knows whether what it holds is visible to
    another process.
    """

    is_process_shared: bool

    async def bump_auth_epochs(
        self, user_ids: tuple[UserID, ...]
    ) -> dict[UserID, int]: ...
    async def read_auth_epochs(
        self, user_ids: tuple[UserID, ...]
    ) -> dict[UserID, int]: ...
    async def read_generation_changes(
        self, since: int, names: tuple[str, ...]
    ) -> GenerationChanges: ...


@dataclass(frozen=True, slots=True)
class AuthorizationStamp:
    """What a session was built under: the user's epoch, the policy
    generation, and the point in this process's adoption of organization
    generations that preceded the build's reads.

    Built only when a session is created or found stale — the fresh-session
    path compares the numbers in place and allocates nothing.
    """

    epoch: int
    generation: int
    org_adopted: int = 0

    def write(self, session: dict[str, object]) -> None:
        """Stamp ``session`` with this stamp.

        The organizations' part is computed from the entries the session
        carries NOW, so it is written after the organization layer has
        materialized them; a session carrying none has no such stamp.
        """
        session[AUTH_EPOCH_SESSION_KEY] = self.epoch
        session[POLICY_GENERATION_SESSION_KEY] = self.generation
        orgs = session.get(_ORGS_SESSION_KEY)
        if orgs:
            session[ORG_GENERATION_SESSION_KEY] = _org_stamp(orgs, self.org_adopted)
        else:
            session.pop(ORG_GENERATION_SESSION_KEY, None)


def _pinned_table() -> dict[UserID, int]:
    """An empty table for an epoch authority, pinned: the authority lives for
    the process once installed, and the request path loads its table."""
    return immortal({})


@dataclass(slots=True)
class LocalAuthEpochs:
    """Epoch authority for a process whose sessions live in its own memory.

    Correct precisely because the sessions it describes are here too: no other
    process can be holding one this counter fails to describe.

    Reads take no lock: a dict lookup and an attribute load are each atomic,
    and every writer holds ``_lock`` for its read-modify-write. The published
    ``generation`` is pinned, so the comparison every request makes against it
    touches no shared reference count — and so is the epoch table, with every
    value written into it: every authenticated request loads the table to
    read its user's epoch, and an ordinary table there is a reference count
    every serving thread writes.
    """

    _epochs: dict[UserID, int] = field(default_factory=_pinned_table)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    generation: int = 0
    #: A class attribute rather than a property: the request path asks it of
    #: every session that carries organizations, and a property reached by
    #: name is a call.
    is_shared: ClassVar[bool] = False

    def peek(self, user_id: UserID) -> int:
        return self._epochs.get(user_id, 0)

    async def read(self, user_id: UserID) -> int:
        return self._epochs.get(user_id, 0)

    async def bump(self, user_id: UserID) -> int:
        return self.bump_local(user_id)

    async def bump_many(self, user_ids: tuple[UserID, ...]) -> dict[UserID, int]:
        with self._lock:
            raised: dict[UserID, int] = {}
            for user_id in user_ids:
                value = immortal(self._epochs.get(user_id, 0) + 1)
                self._epochs[immortal(user_id)] = value
                raised[user_id] = value
            return raised

    def bump_local(self, user_id: UserID) -> int:
        with self._lock:
            value = immortal(self._epochs.get(user_id, 0) + 1)
            self._epochs[immortal(user_id)] = value
            return value

    def publish_generation(self, value: int) -> None:
        """Adopt a committed policy generation. Only ever moves forward."""
        with self._lock:
            if value > self.generation:
                self.generation = immortal(value)


#: The thread's copy of the shared authority's current window. One slot for the
#: process: a thread serves one authority at a time, and the view names the
#: authority it describes, so a view left over from another is simply refreshed.
_EPOCH_WINDOW_SLOT: int = thread_slot("auth.epoch_window")


@dataclass(slots=True, init=False)
class SharedAuthEpochs:
    """Epoch authority for a session store every process can see.

    The counters live in the same store as the sessions, so a bump made by one
    process is read by all of them. What is kept here is a snapshot of what was
    last read, valid for one WINDOW of ``local_ttl_seconds`` seconds; that window is the
    longest a session in another process can go on serving an authorization set
    a write has already replaced.

    A window opens when the first request after the last one closed reads the
    policy and organization generations — once for the whole process, by that
    one request — and it holds every user epoch read during it. A user's epoch
    is read from the store the first time the window is asked for it, and every
    request after that until the window closes is answered from the window.
    An epoch read before the window opened is never served in it: the read that
    started in the old window lands in no window at all.

    The request path takes no lock. Each serving thread keeps its own copy of
    the window's deadline in a native thread slot, so the per-request test is a
    comparison with a float no other thread references; the window's table is
    pinned and so is every value written into it, so looking a user up touches
    no shared reference count. The lock is taken by the writers — a bump, a
    store read landing, a window opening — which together happen once per user
    per window at most, never per request. A user id key is the request's own
    object and is not pinned: pinning it would pin one per user per window, and
    two requests of one user at once are the only readers that share it.

    The snapshot only ever moves FORWARD. A read that started before a local
    bump can come back with the older number, and letting it win would put this
    process back on an epoch it has already decided is finished — so every
    update takes the maximum.

    ``bump_local`` is the synchronous entry point, and it exists because a
    write authority announces a change from inside a transaction's completion
    handler, which cannot await. It raises the local counter at once — this
    process is never behind its own writes — and hands the publish to the
    running loop, retrying on the next read if it has to. Callers that CAN
    await use :meth:`bump`, which reaches the store before it returns.
    """

    store: AuthEpochStore
    clock: Callable[[], float]
    generation: int
    _ttl: float
    #: When the current window closes, and which window it is. Written only
    #: under ``_lock``; the request path reads its thread's copy instead.
    _deadline: float
    _window: int
    #: Raised when ``local_ttl_seconds`` is changed, so every thread's copy of the
    #: window is refused at once rather than when its old deadline passes.
    #: Pinned, so a view compares it by identity for nothing.
    _resets: int
    #: Every epoch this process has seen, forward-only; ``peek`` reads it.
    _epochs: dict[UserID, int]
    #: The epochs read (or raised here) during the current window. Pinned, and
    #: emptied in place when a window opens.
    _current: dict[UserID, int]
    #: One pinned object per epoch VALUE, so a value read again next window is
    #: the object already pinned rather than a new one pinned per read.
    _values: dict[int, int]
    _unpublished: set[UserID]
    _publishing: set[object]
    _lock: threading.Lock
    #: The organization counter value the last read saw; negative until the
    #: first read, which takes the counter as its starting point.
    _org_seen: int
    is_shared: ClassVar[bool] = True

    def __init__(
        self,
        store: AuthEpochStore,
        local_ttl_seconds: float,
        clock: Callable[[], float] = time.monotonic,
        generation: int = 0,
    ) -> None:
        self.store = store
        # The clock is called on every request; pinned, calling it takes no
        # shared reference count.
        self.clock = immortal(clock)
        self.generation = immortal(generation)
        self._ttl = float(local_ttl_seconds)
        self._deadline = float("-inf")
        self._window = 0
        self._resets = 0
        self._epochs = immortal({})
        self._current = immortal({})
        self._values = {}
        self._unpublished = immortal(set())
        self._publishing = set()
        self._lock = threading.Lock()
        self._org_seen = -1

    @property
    def local_ttl_seconds(self) -> float:
        """Seconds one window lasts."""
        return self._ttl

    @local_ttl_seconds.setter
    def local_ttl_seconds(self, seconds: float) -> None:
        """Change the window length. The current window closes now: a window
        opened under the old length would otherwise be served to its end."""
        with self._lock:
            self._ttl = float(seconds)
            self._deadline = float("-inf")
            self._resets = immortal(self._resets + 1)

    def peek(self, user_id: UserID) -> int:
        """The last value read, without going to the store.

        A caller on a synchronous path — a login stamping the session it is
        creating — gets this. It can only be too LOW, because the snapshot never
        moves backwards, and too low costs one re-materialization on a later
        request rather than serving a set a write has replaced.
        """
        return self._epochs.get(user_id, 0)

    async def read(self, user_id: UserID) -> int:
        """The user's epoch, with the policy generation brought up to date too.

        Both come from the store at most once per window: the user's epoch per
        user, the generation per process. A caller reads ``generation``
        straight after this returns.
        """
        if self._unpublished:
            await self._publish_pending()
        now = self.clock()
        view = _tls_get(_EPOCH_WINDOW_SLOT)
        if (
            view is None
            or view.authority is not self
            or view.resets is not self._resets
            or now >= view.deadline
        ):
            await self._enter_window(now)
        value = self._current.get(user_id)
        if value is not None:
            return value
        window = self._window
        fetched = await self.store.read_auth_epochs((user_id,))
        return self._merge(user_id, fetched.get(user_id, 0), window)

    async def _enter_window(self, now: float) -> None:
        """Give this thread a view of the window open at ``now``, opening one
        if the last has closed.

        Opening a window reads the generations first and empties the table
        after, so nothing adopted before ``now`` is served in the new window,
        and the window is measured from ``now`` — before the read started — so
        it never outlasts ``local_ttl_seconds`` from what the read saw. Requests on
        other threads that find the window closed while that read is in flight
        read too, rather than serving the closed window's generation on: the
        closed window may be arbitrarily old when the process has been idle. A
        read that fails leaves the window closed, so the next request reads
        again.
        """
        with self._lock:
            deadline = self._deadline
            resets = self._resets
        if now >= deadline:
            await self._read_generations(now, ())
            with self._lock:
                if now >= self._deadline and resets is self._resets:
                    self._window += 1
                    self._current.clear()
                    self._deadline = now + self._ttl
                deadline = self._deadline
                resets = self._resets
        # `+ 0.0` makes the thread's own float: the view is read on every
        # request, and sharing the window's float object would put its
        # reference count back on the path this view exists to take it off.
        _tls_set(_EPOCH_WINDOW_SLOT, _EpochWindowView(self, deadline + 0.0, resets))

    async def know_orgs(self, orgs: list[dict[str, object]]) -> None:
        """Read the generation of every organization in ``orgs`` this process
        has never read, in one round trip. Nothing to do on the common path.

        The window's read only returns organizations that CHANGED since the
        counter value this process last saw; an organization that changed
        before this process started reading is read here, the first time a
        session names it, and kept current by the window's read after that.
        """
        unknown = _org_ids_unknown(orgs)
        if unknown:
            await self._read_generations(self.clock(), unknown)

    async def _read_generations(self, now: float, org_ids: tuple[int, ...]) -> None:
        """One read of the shared generations: the policy generation, every
        organization raised past the counter value last seen, and ``org_ids``
        outright. Adopts all of it, forward only."""
        with self._lock:
            since = self._org_seen
        wanted = org_ids
        if since < 0:
            # The first read takes the counter as its starting point, so it
            # also re-reads every organization this process already holds a
            # value for: one of them may have moved in another process before
            # that starting point.
            with _org_book.lock:
                held = tuple(_org_book.values)
            wanted = tuple(dict.fromkeys((*held, *org_ids)))
        names = tuple(f"{ORG_GENERATION_PREFIX}{org_id}" for org_id in wanted)
        changes = await self.store.read_generation_changes(since, names)
        found = dict(changes.orgs)
        # An organization named and not returned has never been raised: it is
        # recorded at 0, which is what makes it known.
        for org_id in wanted:
            found.setdefault(org_id, 0)
        _org_book.adopt(found)
        with self._lock:
            if changes.policy > self.generation:
                self.generation = immortal(changes.policy)
            if changes.org_seq > self._org_seen:
                self._org_seen = changes.org_seq

    async def bump(self, user_id: UserID) -> int:
        return (await self.bump_many((user_id,)))[user_id]

    async def bump_many(self, user_ids: tuple[UserID, ...]) -> dict[UserID, int]:
        """Raise several users' epochs in ONE store round trip."""
        window = self._window
        raised = await self.store.bump_auth_epochs(user_ids)
        with self._lock:
            self._unpublished.difference_update(user_ids)
        return {
            user_id: self._merge(user_id, value, window)
            for user_id, value in raised.items()
        }

    def bump_local(self, user_id: UserID) -> int:
        with self._lock:
            value = self._pinned(self._epochs.get(user_id, 0) + 1)
            self._epochs[user_id] = value
            # This process's own write is current by definition: the window
            # serves it from now on, before the store has it.
            self._current[user_id] = value
            self._unpublished.add(user_id)
        self._schedule_publish()
        return value

    def publish_generation(self, value: int) -> None:
        """Adopt a policy generation this process committed. Forward only.

        The window is left alone: another process's later bump is still picked
        up when the window closes.
        """
        with self._lock:
            if value > self.generation:
                self.generation = immortal(value)

    def _pinned(self, value: int) -> int:
        """The pinned object for an epoch value. Caller holds ``_lock``.

        Bounded by the number of distinct epoch values, which only a bump
        creates — never by how often a value is read."""
        pinned = self._values.get(value)
        if pinned is None:
            pinned = immortal(value)
            self._values[pinned] = pinned
        return pinned

    def _merge(self, user_id: UserID, value: int, window: int) -> int:
        """Adopt ``value`` for ``user_id``, forward only. It joins the current
        window only if it was read in it: a read that began before the window
        opened may describe a state the window's generation read has already
        moved past."""
        with self._lock:
            merged = self._pinned(max(self._epochs.get(user_id, 0), value))
            self._epochs[user_id] = merged
            if window == self._window:
                self._current[user_id] = merged
            return merged

    def _schedule_publish(self) -> None:
        """Put the pending bumps on the running loop, if there is one.

        With no loop running there is nothing to schedule onto, and the next
        awaited read or bump publishes them instead — which is enough, because
        a process with no event loop is not serving requests either.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._publish_pending())
        # A task nothing references can be collected mid-flight; the set holds
        # it until it finishes.
        self._publishing.add(task)
        task.add_done_callback(self._publishing.discard)

    async def _publish_pending(self) -> None:
        """Publish every pending bump in one store round trip."""
        with self._lock:
            pending = tuple(self._unpublished)
            self._unpublished.clear()
            window = self._window
        if not pending:
            return
        try:
            raised = await self.store.bump_auth_epochs(pending)
        # blind-except: a store that cannot take the bump right now must not
        # abort the write that raised it. The users go back on the pending
        # list and the next read publishes them; until then this process is
        # correct and the others are not, which is the same window the TTL
        # already defines.
        except Exception as exc:
            with self._lock:
                self._unpublished.update(pending)
            logger.opt(exception=True).warning(
                "auth epochs for {count} user(s) could not be published to the "
                "session store: {err}",
                count=len(pending),
                err=exc,
            )
            return
        for user_id, value in raised.items():
            self._merge(user_id, value, window)


@dataclass(frozen=True, slots=True)
class _EpochWindowView:
    """One thread's copy of a shared authority's open window.

    Built once per window per thread, never per request. ``deadline`` is this
    thread's own float, ``resets`` the authority's pinned reset count when the
    view was taken.
    """

    authority: SharedAuthEpochs
    deadline: float
    resets: int


@dataclass(frozen=True, slots=True)
class _InvalidationHook:
    """One observer of a user's authorization changing, and what it does about it.

    ``ends_session`` is the whole distinction. A hook that DROPS a cache can be
    called for any change, because dropping a cache costs a recomputation and
    nothing else. A hook that DESTROYS a user's sessions cannot: called for a
    change the user did not make, it signs them out of something they were
    using. Those are called only when a caller means to end the sessions.
    """

    call: Callable
    ends_session: bool


# The authority in force. Pinned at every install: the request path loads it
# once per request that carries a session, and an ordinary module-level object
# read per request is a reference count every serving thread writes.
_auth_epochs: LocalAuthEpochs | SharedAuthEpochs = immortal(LocalAuthEpochs())
_session_invalidation_hooks: list[_InvalidationHook] = []
# Guards the authority reference and the hooks list. Registration/mutation are
# rare; under free-threading (no GIL) an unguarded rebind or list mutation can
# lose an entry, so every read/write of the pair holds this lock. The
# authorities keep their own locks over their own maps.
_invalidation_lock = threading.Lock()


def register_session_invalidation_hook(
    hook: Callable, *, ends_session: bool = False
) -> None:
    """Register a callback invoked as ``hook(user_id)`` when their access changes.

    This is the registry of things that hold a copy of what a user may do. The
    default registration is for the ones that merely CACHE it — an API-key
    middleware's role map, say — and they are called whenever the answer
    changes, because dropping a cache is always safe::

        register_session_invalidation_hook(middleware.drop_cached_roles)

    Pass ``ends_session=True`` for a hook that destroys the user's sessions,
    such as a store's ``invalidate_for_user``. Those are called only by
    :func:`end_user_sessions`, never by an authorization change — a change is
    usually made by somebody else, and ending a session over one signs a person
    out of something they were using::

        register_session_invalidation_hook(store.invalidate_for_user,
                                           ends_session=True)

    The hook may be sync OR async (its result is awaited if it is a
    coroutine/future).

    Duplicate policy: an observer list that DEDUPs by identity — the same
    callable registered twice is invoked once — and is removable via
    ``unregister_session_invalidation_hook``. Re-registering the same callable
    as ``ends_session=True`` upgrades the entry, so what a hook DOES does not
    depend on which of two registrars reached it first: one caller knowing it
    is a session store settles it for both.
    """
    with _invalidation_lock:
        for index, entry in enumerate(_session_invalidation_hooks):
            if entry.call != hook:
                continue
            if ends_session and not entry.ends_session:
                _session_invalidation_hooks[index] = _InvalidationHook(
                    call=hook, ends_session=True
                )
            return
        _session_invalidation_hooks.append(
            _InvalidationHook(call=hook, ends_session=ends_session)
        )


def unregister_session_invalidation_hook(hook: Callable) -> None:
    """Remove a previously registered invalidation hook (no-op if absent)."""
    with _invalidation_lock:
        _session_invalidation_hooks[:] = [
            entry for entry in _session_invalidation_hooks if entry.call != hook
        ]


async def _fire_invalidation_hooks(user_id, *, ending: bool) -> None:
    """Call the hooks this event is for, each isolated from the others.

    ``ending`` False calls the cache-dropping hooks only; True calls those AND
    the ones that destroy sessions. Best-effort per hook: one failing store must
    not stop the others, and the epoch bump the caller already performed is the
    signal that lands whatever any hook does.
    """
    with _invalidation_lock:
        hooks = [
            entry.call
            for entry in _session_invalidation_hooks
            if ending or not entry.ends_session
        ]
    for hook in hooks:
        try:
            result = hook(user_id)
            if asyncio.iscoroutine(result) or asyncio.isfuture(result):
                await result
        # A misbehaving hook must not abort the write or block the remaining
        # hooks; the epoch bump is the guaranteed signal, so a failing one is
        # logged and skipped, never propagated into the write that triggered it.
        # blind-except: best-effort fan-out to independent caches and stores
        except Exception as exc:
            logger.opt(exception=True).warning(
                "authorization-change hook {hook!r} failed for user_id={uid}: {err}",
                hook=hook,
                uid=user_id,
                err=exc,
            )


def set_auth_epoch_store(store: object) -> SharedAuthEpochs | None:
    """Put the auth epoch in ``store`` when ``store`` is shared between processes.

    Called by :class:`~hyperdjango.auth.sessions.SessionAuth` with whatever
    store it serves from. A store that keeps its sessions in this process's
    memory changes nothing: the map already here describes every session there
    is. A store that declares ``is_process_shared`` becomes the authority, so an
    authorization change made in one process is seen by the next request in
    every other one — which is the whole difference between a de-escalation
    that lands and one that lands on one machine.

    A store that is shared but cannot carry a counter is declined with a
    warning rather than silently accepted: the deployment would look
    coordinated and not be.

    Installing the same store twice keeps the snapshot already warmed. Returns
    the authority now in force, or None when the store did not become one, so
    the caller can tell whether it is the one that put it there.
    """
    # dynamic-attr: the session store is a plug-in point — any object with
    # get/create/update/delete is a valid store, so whether it is shared and
    # whether it can hold a counter are capability probes, not attributes of a
    # known type. A store that says nothing is process-local, which is the
    # assumption that cannot be wrong in a dangerous direction.
    if not getattr(store, "is_process_shared", False):
        return None
    # dynamic-attr: see above — raising the counter is half the epoch contract.
    bump = getattr(store, "bump_auth_epochs", None)
    # dynamic-attr: see above — reading it back is the other half.
    read = getattr(store, "read_auth_epochs", None)
    # dynamic-attr: see above — the policy generation is read from the same
    # place, so a policy change made in one process reaches the others.
    read_generation = getattr(store, "read_generation_changes", None)
    if not callable(bump) or not callable(read) or not callable(read_generation):
        logger.warning(
            "session store {store!r} is process-shared but holds no auth "
            "epoch and policy generation, so an authorization change made in "
            "one process will not reach the sessions another process is serving",
            store=type(store).__name__,
        )
        return None
    with _invalidation_lock:
        global _auth_epochs
        if isinstance(_auth_epochs, SharedAuthEpochs) and _auth_epochs.store is store:
            return _auth_epochs
        _auth_epochs = immortal(
            SharedAuthEpochs(
                store=store,
                local_ttl_seconds=float(get_setting("AUTH_EPOCH_LOCAL_TTL_SECONDS")),
                generation=_auth_epochs.generation,
            )
        )
        return _auth_epochs


def reset_auth_epoch_authority(only: object = None) -> None:
    """Put the epoch back in this process's memory.

    For a process tearing down the application that installed a shared store —
    a test building several, a runtime that swaps stores — so the next one does
    not inherit an authority pointed at a store nobody is serving from.

    ``only`` names an authority to stand down: the reset happens just when that
    is still the one in force, so an application closing after another replaced
    it takes nothing away from the one still running.
    """
    with _invalidation_lock:
        global _auth_epochs
        if only is not None and _auth_epochs is not only:
            return
        _auth_epochs = immortal(LocalAuthEpochs(generation=_auth_epochs.generation))


def auth_epoch_is_shared() -> bool:
    """True when a bump here is seen by every other process."""
    return _auth_epochs.is_shared


def get_auth_epoch(user_id) -> int:
    """A user's auth epoch as this process last saw it (0 if never bumped).

    The synchronous read, for callers that cannot await: a login stamping the
    session it is creating, the admin's session gate. Under a shared authority
    it answers from the snapshot, which can only be too LOW — the snapshot
    never moves backwards — and a stamp that is too low costs one
    re-materialization on a later request rather than serving an authorization
    set that has been replaced.

    A caller on an asynchronous path asks :func:`aget_auth_epoch` instead, and
    gets the value every process agrees on.
    """
    if user_id is None:
        return 0
    return _auth_epochs.peek(user_id)


async def aget_auth_epoch(user_id) -> int:
    """A user's auth epoch, read from wherever the sessions live.

    This is what the request path compares a session's stamp against. Against a
    shared store it is a read of that store, reused for
    ``AUTH_EPOCH_LOCAL_TTL_SECONDS`` seconds; against a process-local one it is a dict
    lookup.
    """
    if user_id is None:
        return 0
    return await _auth_epochs.read(user_id)


def bump_auth_epoch(user_id) -> int:
    """Raise a user's auth epoch from a synchronous caller.

    The local counter moves at once, so this process is never behind its own
    write; under a shared authority the publish to the store is handed to the
    running loop and retried on the next read if it fails. A caller that can
    await uses :func:`abump_auth_epoch`, which does not return until every
    process can see the new value.
    """
    if user_id is None:
        return 0
    return _auth_epochs.bump_local(user_id)


async def abump_auth_epoch(user_id) -> int:
    """Raise a user's auth epoch, reaching the shared store before returning."""
    if user_id is None:
        return 0
    return await _auth_epochs.bump(user_id)


def policy_generation() -> int:
    """The policy generation this process has adopted."""
    return _auth_epochs.generation


def publish_policy_generation(value: int) -> None:
    """Adopt a committed policy generation in this process. Forward only.

    What :func:`bump_policy_generation` calls after COMMIT. Public for the one
    other caller that learns a committed value — a test, or a process told of
    another's write out of band.
    """
    _auth_epochs.publish_generation(value)


async def bump_policy_generation(db) -> int:
    """Raise the policy generation inside the caller's transaction.

    The row is written on ``db``, so it commits or rolls back with the policy
    write it announces, and its row lock orders concurrent policy writers — a
    writer that raises it FIRST holds that order for the rest of its
    transaction. The new value is published to this process after COMMIT (at
    once when ``db`` has no transaction open, because the statement has then
    already committed), so no request can see the new number before the rows
    it describes are visible. Other processes read it from the session store
    within ``AUTH_EPOCH_LOCAL_TTL_SECONDS``.

    One statement for the whole change, however many users it reaches: every
    session compares its stamp on its next request and rebuilds itself.
    """
    value = await raise_named_generation(db, POLICY_GENERATION)
    # ``db`` is whatever connection the checker was given, including the
    # synchronous Django-backed one, which answers in_transaction() but keeps
    # no commit callbacks — so the autocommit case publishes here rather than
    # through on_commit.
    if db.in_transaction():
        db.on_commit(lambda: publish_policy_generation(value))
    else:
        publish_policy_generation(value)
    return value


async def bump_org_generation(db, org_id: int) -> int:
    """Raise ONE organization's generation inside the caller's transaction.

    For a change that concerns a single organization and nothing outside it —
    taken out of or returned to service, suspended, renamed, one of its own
    roles given different permissions. The sessions that carry the
    organization rebuild on their next request; every other session on the
    platform is untouched, where raising the policy generation rebuilt all of
    them.

    Written on ``db`` like :func:`bump_policy_generation`, so it commits or
    rolls back with the change, and published to this process after COMMIT
    (at once when ``db`` has no transaction open). Other processes read it
    within ``AUTH_EPOCH_LOCAL_TTL_SECONDS``.
    """
    value = await db.query_val(
        _BUMP_ORG_GENERATION_SQL, ORG_CHANGES, f"{ORG_GENERATION_PREFIX}{org_id}"
    )
    if db.in_transaction():
        db.on_commit(lambda: publish_org_generation(org_id, value))
    else:
        publish_org_generation(org_id, value)
    return value


async def read_policy_generation(db) -> int:
    """The committed policy generation, read from ``db`` (0 if never raised)."""
    return await read_named_generation(db, POLICY_GENERATION)


def current_authorization_stamp(user_id) -> AuthorizationStamp:
    """The stamp a session being created now carries.

    Read BEFORE the authorization set it will describe is loaded: a change that
    commits in between then leaves the session stamped behind the rows it read,
    which costs one rebuild, never a set stamped ahead of what it holds.

    Synchronous, because login is not an async-only entry point; under a shared
    authority it answers from the snapshot, which can only be too LOW.
    """
    authority = _auth_epochs
    epoch = 0 if user_id is None else authority.peek(user_id)
    return AuthorizationStamp(epoch, authority.generation, _org_book.seq)


async def live_authorization_stamp(user_id) -> AuthorizationStamp:
    """The stamp a session being built now carries, read from the authority.

    The asynchronous form of :func:`current_authorization_stamp`, for a login
    that can await: under a shared store it reads the live pair (within the
    reuse window) rather than the snapshot. Read it BEFORE loading the
    authorization set the session will hold.
    """
    authority = _auth_epochs
    epoch = 0 if user_id is None else await authority.read(user_id)
    return AuthorizationStamp(epoch, authority.generation, _org_book.seq)


async def stale_authorization_stamp(
    session: dict[str, object], user_id
) -> AuthorizationStamp | None:
    """None when ``session`` still describes the true authorization set.

    Otherwise the live stamp, for the rebuilt session to carry. The ONE
    freshness decision: SessionAuth (HTTP and the WebSocket upgrade, through
    ``SessionAuth.resolve``) and the admin panel's gate all ask it.

    The cost on a fresh session is the user's cached epoch read plus one
    comparison against the adopted policy generation — no database read — and,
    for a session carrying organizations, one lookup per organization in the
    pinned generation table. An organization changed elsewhere reaches exactly
    the sessions that carry it; nobody else's stamp moves.
    """
    authority = _auth_epochs
    epoch = 0 if user_id is None else await authority.read(user_id)
    generation = authority.generation
    orgs = session.get(_ORGS_SESSION_KEY)
    if orgs:
        if authority.is_shared:
            await authority.know_orgs(orgs)
        org_generation = _org_generation_sum(orgs)
    else:
        org_generation = 0
    if (
        session.get(AUTH_EPOCH_SESSION_KEY, 0) == epoch
        and session.get(POLICY_GENERATION_SESSION_KEY, 0) == generation
        and session.get(ORG_GENERATION_SESSION_KEY, 0) == org_generation
    ):
        return None
    # The adoption point is read AFTER this compare's own reads, and before
    # the rebuild's: an organization adopted during the rebuild is stamped as
    # unseen and costs one more rebuild, never a missed change.
    return AuthorizationStamp(epoch, generation, _org_book.seq)


async def invalidate_user_sessions(user_id) -> None:
    """Announce that a user's authorization changed. Does NOT end their session.

    Raises the auth epoch, which is what makes every live session of theirs —
    in this process and in every other one, when the store is shared —
    re-materialize its authorization set from the database on its next request
    and then carry on. The demoted admin's next request runs with the roles
    they now have; the recipient of a transferred organization keeps the tab
    they had open and gains the owner role in it.

    It used to also drop every one of the user's sessions from every registered
    store. That is the right answer to "this credential is finished" and the
    wrong one to "this user's authorization moved", and a write authority
    raises this signal for the people a change AFFECTS rather than the person
    who made it. None of them has a response in flight to carry a fresh cookie,
    so the change somebody else made signed them out of a product they were
    using. Ending a session is :func:`end_user_sessions`, and the three
    situations that call for it — a logout, a password change, an operator
    revoking access — all know which one they are.

    Every hook that merely CACHES the user's authorization is still called, and
    has to be: an API-key middleware holding a role map would otherwise keep
    authorizing on a role that has been revoked, for a full cache lifetime.
    Dropping a cache costs a recomputation. Only the hooks that destroy
    sessions are held back.
    """
    if user_id is None:
        return
    await abump_auth_epoch(user_id)
    await _fire_invalidation_hooks(user_id, ending=False)


async def invalidate_users_sessions(user_ids) -> None:
    """:func:`invalidate_user_sessions` for several users, in one store write.

    For a change that genuinely moves each of these users' own authorization —
    a bulk deactivation, a bulk role grant. Their epochs are raised together
    (one multi-row upsert against a shared store), then each user's cache hooks
    run. A change to the POLICY is not this: it raises
    :func:`bump_policy_generation` once and reaches every holder without
    naming any of them.
    """
    unique = tuple(dict.fromkeys(uid for uid in user_ids if uid is not None))
    if not unique:
        return
    await _auth_epochs.bump_many(unique)
    for user_id in unique:
        await _fire_invalidation_hooks(user_id, ending=False)


async def end_user_sessions(user_id) -> None:
    """End every live session a user has, everywhere.

    For the three things that mean the credential itself is finished: a logout
    from all devices, a password change, an operator revoking access. Raises
    the epoch — so a store that did not hear about it still refuses — and then
    invokes every registered hook, the session-destroying ones included, so
    each store drops the user's rows outright.

    An authorization CHANGE does not belong here. It goes through
    :func:`invalidate_user_sessions`, which re-materializes the session instead
    of destroying it.
    """
    if user_id is None:
        return
    await abump_auth_epoch(user_id)
    await _fire_invalidation_hooks(user_id, ending=True)


# ── Policy documents ──────────────────────────────────────────────────────────
#
# export_policy / import_policy are a codec: a policy written out and read back
# must be the same policy, or the import refuses by name. Every reference is by
# natural key, because row ids are not portable between databases.

#: The document version this platform writes and reads. Version 3 scopes every
#: group, grant and membership by ``tenant_kind`` AND ``tenant_id``: an id alone
#: names no tenant, so a version-2 document cannot say which one it meant.
POLICY_VERSION = 3

type PolicyRef = dict[str, str | int | None]
type PolicyRow = dict[str, str | int | bool | None | PolicyRef | RuleConfigDict]
type PolicyDocument = dict[str, int | str | list[PolicyRow]]

_POLICY_SECTIONS = (
    "groups",
    "permissions",
    "user_groups",
    "group_permissions",
    "user_permissions",
    "object_permissions",
    "permission_rules",
    "field_permissions",
)
# Children before parents, for a clear inside the import transaction.
_POLICY_TABLES_CHILDREN_FIRST = (
    "hyper_field_permissions",
    "hyper_permission_rules",
    "hyper_object_permissions",
    "hyper_user_permissions",
    "hyper_group_permissions",
    "hyper_user_groups",
    "hyper_permissions",
    "hyper_groups",
)


class _PolicyRefused(Exception):
    """Unwinds an import's transaction when a reference cannot be resolved.

    The refusals themselves are returned to the caller; this only carries the
    rollback out of the ``transaction()`` block.
    """


def _group_key(ref: PolicyRef | PolicyRow) -> tuple[str, str | None, int | None]:
    return (ref["name"], ref["tenant_kind"], ref["tenant_id"])


def _is_int(value: object) -> bool:
    # bool is an int subclass; a document that says ``true`` for a tenant id
    # or a priority is refused, not read as 1.
    return type(value) is int


def _is_opt_int(value: object) -> bool:
    return value is None or type(value) is int


def _is_text(value: object) -> bool:
    return type(value) is str and value != ""


#: Every tenant kind's stored value — what a document's ``tenant_kind`` may say.
_TENANT_KIND_VALUES: frozenset[str] = frozenset(k.value for k in TenantKind)


def _is_scope(row: PolicyRef | PolicyRow) -> bool:
    """True when ``row`` carries a well-formed scope: ``tenant_kind`` and
    ``tenant_id`` both null (global), or a known kind with an integer id."""
    kind = row.get("tenant_kind")
    tenant_id = row.get("tenant_id")
    if kind is None and tenant_id is None:
        return "tenant_kind" in row and "tenant_id" in row
    return type(kind) is str and kind in _TENANT_KIND_VALUES and _is_int(tenant_id)


_SCOPE_SHAPE = (
    "'tenant_kind' (one of "
    + ", ".join(sorted(k.value for k in TenantKind))
    + ") and 'tenant_id' (int), both set or both null"
)


def _check_group_ref(
    ref: object, where: str, errors: list[str], *, optional: bool
) -> None:
    if ref is None:
        if not optional:
            errors.append(f"{where}: a group reference is required")
        return
    if (
        type(ref) is not dict
        or not _is_text(ref.get("name"))
        or set(ref) != {"name", "tenant_kind", "tenant_id"}
        or not _is_scope(ref)
    ):
        errors.append(
            f"{where}: a group reference is {{'name': str, 'tenant_kind', "
            f"'tenant_id'}} with {_SCOPE_SHAPE}"
        )


def _check_perm_ref(ref: object, where: str, errors: list[str]) -> None:
    if (
        type(ref) is not dict
        or set(ref) != {"codename", "model_name"}
        or not _is_text(ref.get("codename"))
        or not _is_text(ref.get("model_name"))
    ):
        errors.append(
            f"{where}: a permission reference is {{'codename': str, 'model_name': str}}"
        )


def _check_holder(row: PolicyRow, where: str, errors: list[str]) -> None:
    """Exactly one of ``username`` / ``group`` holds a per-object or per-field grant."""
    has_user = row.get("username") is not None
    has_group = row.get("group") is not None
    if has_user == has_group:
        errors.append(f"{where}: exactly one of 'username' and 'group' is required")
    if has_user and not _is_text(row["username"]):
        errors.append(f"{where}.username: a non-empty string is required")
    if has_group:
        _check_group_ref(row["group"], f"{where}.group", errors, optional=False)


def _validate_policy_document(data: object) -> list[str]:
    """Every way ``data`` is not a policy this platform can write, by name.

    Shape only — types, required keys, known rule types and parseable
    configs, access levels, duplicate natural keys. What the document refers
    to is checked against the database by the import itself, inside its
    transaction.
    """
    if type(data) is not dict:
        return ["a policy document is a JSON object"]
    version = data.get("version")
    if version != POLICY_VERSION:
        return [
            f"Unsupported policy version: {version!r} (this platform reads "
            f"version {POLICY_VERSION}; export the policy again to upgrade it)"
        ]
    errors: list[str] = []
    rows: dict[str, list[PolicyRow]] = {}
    for name in _POLICY_SECTIONS:
        section = data.get(name, [])
        if type(section) is not list or any(type(row) is not dict for row in section):
            errors.append(f"{name}: a list of objects is required")
            rows[name] = []
            continue
        rows[name] = section

    seen_groups: set[tuple[str, str | None, int | None]] = set()
    for index, group in enumerate(rows["groups"]):
        where = f"groups[{index}]"
        if not _is_text(group.get("name")) or not _is_scope(group):
            errors.append(f"{where}: 'name' (str) and {_SCOPE_SHAPE} required")
            continue
        if not _is_int(group.get("priority")):
            errors.append(f"{where}.priority: an integer is required")
        if type(group.get("rate_limit_tier")) is not str:
            errors.append(f"{where}.rate_limit_tier: a string is required")
        if not _is_opt_int(group.get("org_rank")):
            errors.append(f"{where}.org_rank: an integer or null is required")
        _check_group_ref(group.get("parent"), f"{where}.parent", errors, optional=True)
        key = _group_key(group)
        if key in seen_groups:
            errors.append(f"{where}: group {key!r} appears twice")
        seen_groups.add(key)

    seen_perms: set[tuple[str, str]] = set()
    for index, perm in enumerate(rows["permissions"]):
        where = f"permissions[{index}]"
        if not all(_is_text(perm.get(k)) for k in ("codename", "name", "model_name")):
            errors.append(f"{where}: 'codename', 'name', 'model_name' (str) required")
            continue
        key = (perm["codename"], perm["model_name"])
        if key in seen_perms:
            errors.append(f"{where}: permission {key!r} appears twice")
        seen_perms.add(key)

    for index, row in enumerate(rows["user_groups"]):
        where = f"user_groups[{index}]"
        if not _is_text(row.get("username")):
            errors.append(f"{where}.username: a non-empty string is required")
        _check_group_ref(row.get("group"), f"{where}.group", errors, optional=False)
        if not _is_scope(row):
            errors.append(f"{where}: {_SCOPE_SHAPE} required")

    for index, row in enumerate(rows["group_permissions"]):
        where = f"group_permissions[{index}]"
        _check_group_ref(row.get("group"), f"{where}.group", errors, optional=False)
        _check_perm_ref(row.get("permission"), f"{where}.permission", errors)
        if not _is_scope(row):
            errors.append(f"{where}: {_SCOPE_SHAPE} required")

    for index, row in enumerate(rows["user_permissions"]):
        where = f"user_permissions[{index}]"
        if not _is_text(row.get("username")):
            errors.append(f"{where}.username: a non-empty string is required")
        _check_perm_ref(row.get("permission"), f"{where}.permission", errors)
        if not _is_scope(row):
            errors.append(f"{where}: {_SCOPE_SHAPE} required")

    for index, row in enumerate(rows["object_permissions"]):
        where = f"object_permissions[{index}]"
        _check_holder(row, where, errors)
        _check_perm_ref(row.get("permission"), f"{where}.permission", errors)
        if (
            not _is_text(row.get("object_model"))
            or type(row.get("object_id")) is not str
        ):
            errors.append(f"{where}: 'object_model' and 'object_id' (str) required")

    for index, row in enumerate(rows["permission_rules"]):
        where = f"permission_rules[{index}]"
        _check_perm_ref(row.get("permission"), f"{where}.permission", errors)
        rule_type = row.get("rule_type")
        if type(rule_type) is not str or _RULE_EVALUATORS.get(rule_type) is None:
            errors.append(
                f"{where}.rule_type: {rule_type!r} is not a registered rule type"
            )
        elif type(row.get("rule_config")) is not dict:
            errors.append(f"{where}.rule_config: an object is required")
        else:
            try:
                rule_config_from_json(rule_type, row["rule_config"])
            except (TypeError, ValueError) as exc:
                errors.append(f"{where}.rule_config: {exc}")
        if row.get("group") is not None:
            _check_group_ref(row["group"], f"{where}.group", errors, optional=False)
        if row.get("username") is not None and not _is_text(row["username"]):
            errors.append(f"{where}.username: a non-empty string is required")
        if not _is_int(row.get("priority")):
            errors.append(f"{where}.priority: an integer is required")
        if type(row.get("is_deny")) is not bool:
            errors.append(f"{where}.is_deny: a boolean is required")

    for index, row in enumerate(rows["field_permissions"]):
        where = f"field_permissions[{index}]"
        _check_holder(row, where, errors)
        if not _is_text(row.get("model_name")) or not _is_text(row.get("field_name")):
            errors.append(f"{where}: 'model_name' and 'field_name' (str) required")
        if row.get("access") not in _ACCESS_RANK:
            errors.append(
                f"{where}.access: {row.get('access')!r} is not one of "
                f"{sorted(_ACCESS_RANK)}"
            )
    return errors


@dataclass(frozen=True, slots=True)
class ScopedAuthorization:
    """A user's roles in every scope, and their permissions inside one of them.

    What :meth:`PermissionChecker.roles_and_scoped_permissions` answers with.
    The two halves travel together because they are read together, in one
    statement, by the one caller that needs both: session materialization.

    Attributes:
        roles_by_scope: Scope (the tenant's kind and id, a :class:`TenantKey`)
            → the role names granted in it, sorted. The ``None`` key holds the
            global roles, which are NOT merged into the
            tenant keys — a caller materializing one entry per tenant merges
            them itself, and one that does not wants them apart.
        permissions: Fully-qualified ``"model.codename"`` grants effective in
            the requested tenant, the tenant's own and the global ones alike.
            Empty when no tenant was named.
    """

    roles_by_scope: dict[TenantKey | None, list[str]]
    permissions: frozenset[str]


@dataclass(frozen=True, slots=True)
class PermissionSpec:
    """A permission :meth:`PermissionChecker.ensure_permissions` makes exist.

    ``name`` is the display label a NEW row gets; an existing row keeps its own.
    """

    model_name: str
    codename: str
    name: str = ""


@dataclass(frozen=True, slots=True)
class GroupSpec:
    """A group :meth:`PermissionChecker.ensure_groups` makes exist: a name in
    one scope (``tenant`` — kind and id — None is global), with the
    organization-role rank a NEW row gets (an existing row keeps its own)."""

    name: str
    tenant: TenantKey | None = None
    org_rank: int | None = None


@dataclass(frozen=True, slots=True)
class GroupPermGrant:
    """One global grant of a permission to a group, as
    :meth:`PermissionChecker.grant_group_perms` takes it."""

    group_id: int
    codename: str
    model_name: str


class PermissionChecker:
    """Resolves and caches user permissions from the database."""

    def __init__(
        self,
        db,
        *,
        actor: Actor | None = None,
        defer_invalidation: Callable | None = None,
    ):
        require_sync_callable(
            defer_invalidation,
            owner="PermissionChecker",
            param="defer_invalidation",
        )
        self.db = db
        # Who is making the changes this checker performs, as the activity
        # trail records it (hyperdjango.audit). Optional because most reads
        # have no actor to name; a mutation without one is recorded as the
        # system's (nobody), and with one the trail says by whom.
        self._actor = SYSTEM_ACTOR if actor is None else actor
        # Where "this user's authorization changed" is announced. None means
        # announce it here, immediately, which is right for a checker bound to
        # an autocommitting handle. A checker bound to an OPEN transaction
        # passes a sink instead: see _after_authorization_change.
        self._defer_invalidation = defer_invalidation
        # (kind, user primary key, scope) → resolved value. Lives as long as
        # this checker: the codebase builds one per request or per operation,
        # which is the memo's intended lifetime. A long-lived checker calls
        # clear_cache(user) after mutating that user's authorization — every
        # mutating method here already does — or clear_all().
        self._memo: dict[tuple[str, object, object], object] = {}
        # Users whose authorization changed inside this checker's open
        # transaction, announced together after COMMIT (see
        # _after_authorization_change).
        self._pending_invalidations: list[UserID] = []

    async def _record(
        self,
        verb: str,
        target: EntityRef,
        detail: dict[str, JSONValue] | None = None,
        *,
        tenant: TenantKey | None = None,
    ) -> None:
        """Record one authorization change in the activity trail, by this
        checker's actor, in ``tenant`` (None: a site-wide change).

        A failure is logged loudly rather than swallowed. The value of an audit
        trail is being able to say "there is no row, therefore it did not
        happen"; a write that can fail quietly destroys exactly that, and the
        gap is invisible until someone goes looking for a row that should be
        there.

        It still does not raise: refusing the authorization change because its
        record failed would be a worse outcome than an incomplete trail, and
        the caller has usually already committed. Loud, not fatal.
        """
        try:
            await record_activity(
                verb,
                target,
                actor=self._actor,
                detail=detail,
                tenant=tenant,
                db=self.db,
            )
        # blind-except: see the docstring — the record must not be able to
        # undo the change it records, but a silent gap in an audit trail is
        # the failure this logging exists to prevent.
        except Exception:
            logger.exception(
                "RBAC audit write FAILED for {verb} on {target_type}:{target_id} "
                "— the change happened and the trail does not show it",
                verb=verb,
                target_type=target.type,
                target_id=target.key,
            )

    async def _record_many(self, records: list[ActivityRecord]) -> None:
        """Record several authorization changes in ONE statement.

        What a set-based verb writes: the same events its one-at-a-time form
        writes through :meth:`_record`, one per change, inserted together.
        Loud, not fatal, for the reason :meth:`_record` gives — and
        all-or-nothing, so a failure is a gap covering the whole call, logged
        as such.
        """
        if not records:
            return
        try:
            await record_activities(records, actor=self._actor, db=self.db)
        # blind-except: see _record() — the record must not be able to undo
        # the change it records, but a silent gap is what this logging prevents.
        except Exception:
            logger.exception(
                "RBAC audit write FAILED for {count} {verb} row(s) — the "
                "changes happened and the trail does not show them",
                count=len(records),
                verb=records[0].verb,
            )

    async def record_audit(
        self,
        verb: str,
        target: EntityRef,
        detail: dict[str, JSONValue] | None = None,
        *,
        tenant: TenantKey | None | EllipsisType = ...,
    ) -> None:
        """Record one change this checker's actor made in the activity trail.

        The RBAC junction writes record themselves; this is how a caller that
        owns a LARGER change — a membership, an ownership transfer, an
        organization taken out of service — records it in the same trail, with
        the same actor, instead of building a second one beside it.

        ``tenant`` is the tenant (kind and id) the change happened inside; left
        out, it is the active tenant context's, so a change made inside ``org_context``
        lands in that organization's trail.
        """
        await self._record(
            verb,
            target,
            detail,
            tenant=_active_scope() if tenant is ... else tenant,
        )

    def _memo_get(self, kind: str, user, scope: Hashable) -> object | None:
        return self._memo.get((kind, _user_pk(user), scope))

    def _memo_set(self, kind: str, user, scope: Hashable, value: object) -> None:
        self._memo[(kind, _user_pk(user), scope)] = value

    def cached_permissions(
        self, user, tenant: TenantKey | None | EllipsisType = ...
    ) -> set[str] | None:
        """The memoized permission set for ``user`` in a scope, or None.

        ``tenant`` (kind and id; None is the global scope) defaults to the
        active tenant context. Exposed so a test
        or a diagnostic can see whether a check was served from the memo
        without reaching into the checker's storage.
        """
        scope = _active_scope() if tenant is ... else tenant
        cached = self._memo_get(_MEMO_PERMS, user, scope)
        return cached if isinstance(cached, set) else None

    def clear_all(self) -> None:
        """Drop every memoized value."""
        self._memo.clear()

    async def ensure_tables(self):
        """Create auth tables and RBAC indexes if they don't exist.

        Uses create_table_for_model() for all RBAC models — Model definitions
        are the single source of truth for schema. No raw CREATE TABLE SQL.
        """
        await ensure_rbac_tables(db=self.db)

    # ── Permission checking ───────────────────────────────────────────────

    async def has_perm(self, user, perm: str, model_name: str | None = None) -> bool:
        """Check if a user has a specific permission.

        Superuser with is_active=True bypasses all checks.
        Uses cached permissions on the user object when available.

        Codename scoping: pass ``model_name`` (or a fully-qualified
        ``"model.codename"`` as ``perm``) to bind the check to one model. Without
        a model, a bare codename matches ANY model that has it — so a codename
        reused across models (e.g. "publish" on both Article and Invoice) would
        let an Article-publisher pass an Invoice check. Scope the codename to the
        model to avoid this cross-model bleed.
        """
        if not user.is_active:
            return False
        if _is_superuser(user):
            return True

        # A fully-qualified "model.codename" perm scopes itself, even when no
        # explicit model_name is given — match it EXACTLY, never via the
        # any-model fallback below.
        if model_name is None and "." in perm:
            model_name, _, perm = perm.partition(".")

        perms = await self._get_all_permissions(user)
        if model_name:
            return f"{model_name}.{perm}" in perms
        # No model scope — match the codename under any model (may bleed across
        # models sharing a codename; callers scope via model_name to prevent it).
        return any(p.endswith(f".{perm}") or p == perm for p in perms)

    async def has_perms(
        self, user, perm_list: list[str], model_name: str | None = None
    ) -> bool:
        """Check if a user has ALL of the specified permissions."""
        for perm in perm_list:
            if not await self.has_perm(user, perm, model_name):
                return False
        return True

    async def has_model_perms(self, user, model_name: str) -> dict[str, bool]:
        """Get all permission flags for a specific model.

        Returns dict: {"add": bool, "change": bool, "delete": bool, "view": bool}
        """
        return {
            "add": await self.has_perm(user, f"add_{model_name}", model_name),
            "change": await self.has_perm(user, f"change_{model_name}", model_name),
            "delete": await self.has_perm(user, f"delete_{model_name}", model_name),
            "view": await self.has_perm(user, f"view_{model_name}", model_name),
        }

    async def effective_permission_names(self, user) -> list[str]:
        """Every permission ``user`` holds (direct grants and the role tree),
        in both forms :func:`permission_forms` builds — what a principal that
        answers ``has_perm`` without a query materializes once."""
        return permission_forms(await self._get_all_permissions(user))

    async def _get_all_permissions(self, user) -> set[str]:
        """Get all permissions for a user (direct + group with hierarchy).

        Uses a recursive CTE to walk the group parent chain, so a user in
        "editor" (child of "viewer") automatically inherits viewer's permissions.
        Memoized on this checker per (user, tenant scope).
        """
        scope = _active_scope()
        cache = self._memo_get(_MEMO_PERMS, user, scope)
        if cache is not None:
            return cache

        user_id = _user_pk(user)
        if user_id is None:
            return set()

        # Direct user permissions: the active tenant's grants plus global ones.
        # The tenant is matched by kind AND id: organization 7's grants do not
        # hold in plain tenant 7. With no tenant context only global grants
        # count — a grant made inside one tenant must never widen the user's
        # context-free permission set (that set is what a session built outside
        # any context freezes).
        if scope is not None:
            kind, tenant_id = tenant_key_params(scope)
            direct = await self.db.query(
                "SELECT p.codename, p.model_name FROM hyper_permissions p "
                "JOIN hyper_user_permissions up ON p.id = up.permission_id "
                "WHERE up.user_id = $1 AND (up.tenant_id IS NULL OR "
                "(up.tenant_kind = $2::text AND up.tenant_id = $3::bigint))",
                user_id,
                kind,
                tenant_id,
            )
        else:
            direct = await self.db.query(
                "SELECT p.codename, p.model_name FROM hyper_permissions p "
                "JOIN hyper_user_permissions up ON p.id = up.permission_id "
                "WHERE up.user_id = $1 AND up.tenant_id IS NULL",
                user_id,
            )

        # Group permissions WITH hierarchical inheritance via recursive CTE.
        # Walks from the user's direct groups up through parent_id chain.
        # Both the role-tree seed and the permission grants are scoped: under a
        # tenant context the user's global roles plus that tenant's roles seed
        # the tree; with no context only global roles do, so a role held in one
        # organization never leaks into another, into a plain tenant sharing its
        # id, or into the global surface.
        if scope is not None:
            group = await self.db.query(
                f"{_SCOPED_ROLE_TREE}"
                "SELECT DISTINCT p.codename, p.model_name FROM hyper_permissions p "
                "JOIN hyper_group_permissions gp ON p.id = gp.permission_id "
                "WHERE gp.group_id IN (SELECT id FROM role_tree) "
                "AND (gp.tenant_id IS NULL OR "
                "(gp.tenant_kind = $2::text AND gp.tenant_id = $3::bigint))",
                user_id,
                kind,
                tenant_id,
            )
        else:
            group = await self.db.query(
                f"{_GLOBAL_ROLE_TREE}"
                "SELECT DISTINCT p.codename, p.model_name FROM hyper_permissions p "
                "JOIN hyper_group_permissions gp ON p.id = gp.permission_id "
                "WHERE gp.group_id IN (SELECT id FROM role_tree) "
                "AND gp.tenant_id IS NULL",
                user_id,
            )

        perms = set()
        for row in direct:
            codename = row["codename"] if isinstance(row, dict) else row[0]
            model = row["model_name"] if isinstance(row, dict) else row[1]
            perms.add(f"{model}.{codename}")
        for row in group:
            codename = row["codename"] if isinstance(row, dict) else row[0]
            model = row["model_name"] if isinstance(row, dict) else row[1]
            perms.add(f"{model}.{codename}")

        self._memo_set(_MEMO_PERMS, user, scope, perms)
        return perms

    async def _after_authorization_change(self, user_id) -> None:
        """Settle one user's authorization change.

        Drops this checker's memo for them — a memo outliving the grant it was
        computed before is how a revoked permission keeps answering True — and
        then invalidates their live sessions (auth epoch plus every registered
        store hook).

        When the checker was given a ``defer_invalidation`` sink the second
        half is handed to it instead of performed here. A checker bound to an
        open transaction MUST do that: announcing the change while the rows are
        still uncommitted tells every session store and every cache to drop a
        write nothing else can see yet, so a request on another connection
        immediately re-reads the pre-change rows and re-caches them behind the
        drop — and if the transaction then rolls back, every one of that user's
        sessions was destroyed for a change that never happened. The memo drop
        is not deferred: it is this object's own state, and this object dies
        with the transaction either way.
        """
        self.clear_cache_for_id(user_id)
        if self._defer_invalidation is not None:
            self._defer_invalidation(user_id)
            return
        # A checker handed an open transaction without a sink still must not
        # announce before COMMIT, for the reason above: the announcement is
        # queued on the transaction and dropped if it rolls back. Every user
        # the transaction touched is announced by ONE flush — one epoch write
        # for the lot, not one per user. A checker built with no database
        # (build_session_data's, when the application has none) has no
        # transaction to wait for.
        if self.db is not None and self.db.in_transaction():
            self._pending_invalidations.append(user_id)
            self.db.on_commit(self._flush_pending_invalidations)
            return
        await invalidate_user_sessions(user_id)

    async def _flush_pending_invalidations(self) -> None:
        """Announce every user queued by this checker's committed transaction.

        Registered once per queued user and idempotent: the first call after
        COMMIT drains the queue and the rest find it empty. A queue left behind
        by a rolled-back block is announced with the next commit, which costs
        those users one rebuild of a set that did not move, never a missed one.
        """
        pending = self._pending_invalidations
        if not pending:
            return
        self._pending_invalidations = []
        await invalidate_users_sessions(pending)

    async def _begin_policy_change(self) -> None:
        """Announce a change to the POLICY, inside the transaction making it.

        A permission granted to or revoked from a group, a group re-parented, a
        group's field access, an imported policy: each reaches every holder of
        the group, and the holders are not named — the policy generation is
        raised once, in this transaction, and every session compares it on its
        next request. Called FIRST in the writer's transaction so the
        generation row's lock orders concurrent policy writers for the whole
        change. The memo is dropped too, since any user's resolved set here
        may have moved.
        """
        self._memo.clear()
        await bump_policy_generation(self.db)

    async def _begin_group_policy_change(self, group_id: int) -> None:
        """Announce a change to one group's permissions, as narrowly as is true.

        An organization's OWN role — an organization role (``org_rank``) owned
        by one organization (``tenant_id``) with no group beneath it — confers
        its permissions inside that organization and nowhere else: a site-wide
        grant of an organization role counts nowhere, and no platform group may
        sit under one. The sessions its change reaches are the ones carrying
        that organization, so it raises that organization's generation. Every
        other group — a platform group, a catalog role every organization
        shares, a role something else inherits from — raises the policy
        generation, as before.
        """
        await self._begin_groups_policy_change([group_id])

    async def _begin_groups_policy_change(
        self, group_ids: list[int]
    ) -> dict[int, Group]:
        """:meth:`_begin_group_policy_change` for one change reaching several
        groups: ONE announcement for the lot, as narrow as is true of all of
        them.

        When every group is an organization's own leaf role, each distinct
        organization's generation is raised once; when any group is not, the
        policy generation is raised once — it reaches every session, the
        organizations' included, so nothing narrower is added beside it.
        Two statements to classify however many groups there are (the rows,
        then which of the candidates something inherits from).

        Returns the groups that exist, by id — the rows the caller's audit
        needs for each group's trail.
        """
        wanted = list(dict.fromkeys(group_ids))
        groups = {g.id: g for g in await self._group_qs().filter(id__in=wanted).all()}
        # An organization's own role, by id → the organization owning it. Only
        # a role an ORGANIZATION owns: a plain tenant (or a team) sharing the
        # organization's id has no organization generation to raise, so a role
        # it owns takes the policy generation like any other group.
        owned: dict[int, int] = {}
        for g in groups.values():
            if (
                g.tenant_kind is TenantKind.ORGANIZATION
                and g.tenant_id is not None
                and g.org_rank is not None
            ):
                owned[g.id] = g.tenant_id
        inherited: set[int] = set()
        if owned:
            inherited = set(
                await self._group_qs()
                .filter(parent_id__in=list(owned))
                .values_list("parent_id", flat=True)
                .all()
            )
        if any(gid not in owned or gid in inherited for gid in wanted):
            await self._begin_policy_change()
            return groups
        self._memo.clear()
        for org_id in sorted(set(owned.values())):
            await bump_org_generation(self.db, org_id)
        return groups

    def clear_cache(self, user):
        """Drop every memoized value for one user, in every scope.

        Clears model-level permissions, the role tree, rule results and field
        access. Accepts a user object OR a primary key, because the mutating
        methods here know the id while request code holds the object.
        """
        self.clear_cache_for_id(user if _is_pk(user) else _user_pk(user))

    def clear_cache_for_id(self, user_id) -> None:
        """Drop every memoized value for one user id, in every scope."""
        if user_id is None:
            return
        for key in [k for k in self._memo if k[1] == user_id]:
            del self._memo[key]

    async def _get_role_tree(self, user) -> list[int]:
        """Get all group IDs in the user's role hierarchy (direct + ancestors).

        Scoped by the active tenant context exactly like ``_get_all_permissions``:
        under a context the user's global roles plus that tenant's roles seed
        the walk, with no context only the global ones. Object permissions,
        rules and field permissions all resolve through this tree, so a role
        held inside one organization grants that organization's per-object and
        per-field access and nothing outside it.

        Cached per scope on the user object for request lifetime, so switching
        context inside one request cannot serve another tenant's tree.
        """
        scope = _active_scope()
        cached = self._memo_get(_MEMO_ROLE_TREE, user, scope)
        if cached is not None:
            return cached

        user_id = _user_pk(user)
        if user_id is None:
            return []

        tree = await self._get_role_tree_by_id(user_id, tenant=scope)
        self._memo_set(_MEMO_ROLE_TREE, user, scope, tree)
        return tree

    async def _get_role_tree_by_id(
        self, user_id: int, tenant: TenantKey | None | EllipsisType = ...
    ) -> list[int]:
        """Get all group IDs in a user's role hierarchy by user_id directly.

        Same scoping as ``_get_role_tree`` but without requiring a user object;
        ``tenant`` (kind and id; None is the global scope) defaults to the
        active context. Used by ``get_all_field_access()`` during session
        population.
        """
        scope = _active_scope() if tenant is ... else tenant
        if scope is not None:
            rows = await self.db.query(
                f"{_SCOPED_ROLE_TREE}SELECT id FROM role_tree",
                user_id,
                *tenant_key_params(scope),
            )
        else:
            rows = await self.db.query(
                f"{_GLOBAL_ROLE_TREE}SELECT id FROM role_tree",
                user_id,
            )
        return [r["id"] if isinstance(r, dict) else r[0] for r in rows]

    # ── Permission management ─────────────────────────────────────────────

    def _perm_qs(self) -> QuerySet:
        """Permission QuerySet bound to self.db."""
        return authority_objects(Permission, PermissionChecker).using(self.db)

    def _user_perm_qs(self) -> QuerySet:
        """UserPermission QuerySet bound to self.db."""
        return authority_objects(UserPermission, PermissionChecker).using(self.db)

    def _group_perm_qs(self) -> QuerySet:
        """GroupPermission QuerySet bound to self.db."""
        return authority_objects(GroupPermission, PermissionChecker).using(self.db)

    def _obj_perm_qs(self) -> QuerySet:
        """ObjectPermission QuerySet bound to self.db."""
        return authority_objects(ObjectPermission, PermissionChecker).using(self.db)

    def _field_perm_qs(self) -> QuerySet:
        """FieldPermission QuerySet bound to self.db."""
        return authority_objects(FieldPermission, PermissionChecker).using(self.db)

    def _rule_qs(self) -> QuerySet:
        """PermissionRule QuerySet bound to self.db."""
        return authority_objects(PermissionRule, PermissionChecker).using(self.db)

    async def _resolve_perm(self, codename: str, model_name: str) -> Permission | None:
        """Look up a Permission by codename + model_name."""
        return (
            await self._perm_qs()
            .filter(codename=codename, model_name=model_name)
            .first()
        )

    async def create_default_permissions(self, model_name: str, verbose_name: str):
        """Create the 4 default permissions for a model (add, change, delete, view)."""
        await self.ensure_permissions(
            [
                PermissionSpec(
                    model_name, f"{action}_{model_name}", f"Can {action} {verbose_name}"
                )
                for action in sorted(_DEFAULT_ACTIONS)
            ]
        )

    async def create_model_permissions(self, model: type) -> None:
        """The four default permissions of ``model``, named by
        :func:`model_perm_name` — the names HyperAdmin and the REST
        ``ModelPermission`` both check."""
        name = model_perm_name(model)
        await self.create_default_permissions(name, name)

    async def _permissions_named(
        self, pairs: set[tuple[str, str]]
    ) -> dict[tuple[str, str], Permission]:
        """The permissions that exist among ``(model_name, codename)`` pairs,
        by pair. One statement: the rows matching any named codename and any
        named model, narrowed to the exact pairs here."""
        if not pairs:
            return {}
        rows = (
            await self._perm_qs()
            .filter(
                codename__in=sorted({c for _, c in pairs}),
                model_name__in=sorted({m for m, _ in pairs}),
            )
            .all()
        )
        found = {(p.model_name, p.codename): p for p in rows}
        return {pair: perm for pair, perm in found.items() if pair in pairs}

    async def ensure_permissions(
        self, specs: list[PermissionSpec]
    ) -> dict[tuple[str, str], Permission]:
        """Make every permission in ``specs`` exist. Idempotent.

        Defining a permission grants it to nobody, so nothing is announced and
        nothing is audited — the same as the one-at-a-time definitions this
        replaces in the role catalog and ``create_default_permissions``.

        One statement when they all exist; two when some are new (the read,
        then one INSERT of the missing ones, which skips a row another writer
        committed in between); a third only for such a race, to read the rows
        that writer made. Returns every permission by ``(model_name,
        codename)``.

        Raises:
            ValueError: A spec with an empty codename or model name.
        """
        wanted: dict[tuple[str, str], PermissionSpec] = {}
        for spec in specs:
            if not spec.codename or not spec.model_name:
                raise ValueError("a permission needs a codename and a model name")
            wanted.setdefault((spec.model_name, spec.codename), spec)
        found = await self._permissions_named(set(wanted))
        missing = [spec for pair, spec in wanted.items() if pair not in found]
        if not missing:
            return found
        created = await self._perm_qs().bulk_create(
            [
                Permission(
                    codename=spec.codename,
                    name=spec.name or spec.codename,
                    model_name=spec.model_name,
                )
                for spec in missing
            ],
            ignore_conflicts=True,
            unique_fields=("codename", "model_name"),
        )
        for perm in created:
            if perm.id is not None:
                found[(perm.model_name, perm.codename)] = perm
        if len(found) < len(wanted):
            found.update(
                await self._permissions_named(
                    {pair for pair in wanted if pair not in found}
                )
            )
        return found

    async def create_permission(
        self, codename: str, model_name: str, name: str = ""
    ) -> Permission:
        """Define a permission. Nobody holds it yet, so nothing is announced.

        Raises:
            ValueError: An empty codename or model name.
        """
        if not codename or not model_name:
            raise ValueError("a permission needs a codename and a model name")
        perm = Permission(
            codename=codename, name=name or codename, model_name=model_name
        )
        await perm.save(db=self.db)
        await self._record(
            "create_permission",
            EntityRef("permission", perm.id),
            {"codename": codename, "model": model_name},
        )
        return perm

    async def update_permission(
        self, permission_id: int, *, codename: str, model_name: str, name: str
    ) -> Permission:
        """Change a permission's codename, model or display name.

        The codename and model ARE what every grant of the permission confers
        — ``Require.permission`` and the session's permission set match them —
        so changing either is a policy change: one transaction that raises the
        policy generation, and every holder's next request rebuilds under the
        new name. A display-name change grants nothing differently and
        announces nothing.

        Raises:
            ValueError: The permission does not exist, or an empty codename or
                model name.
        """
        if not codename or not model_name:
            raise ValueError("a permission needs a codename and a model name")
        async with self.db.transaction():
            perm = await self._perm_qs().filter(id=permission_id).first()
            if perm is None:
                raise ValueError(f"permission {permission_id} does not exist")
            before = {
                "codename": perm.codename,
                "model_name": perm.model_name,
                "name": perm.name,
            }
            after = {"codename": codename, "model_name": model_name, "name": name}
            moved = {key: value for key, value in after.items() if before[key] != value}
            if not moved:
                return perm
            if "codename" in moved or "model_name" in moved:
                await self._begin_policy_change()
            await self._perm_qs().filter(id=permission_id).update(**moved)
            perm.codename = codename
            perm.model_name = model_name
            perm.name = name
            await self._record(
                "update_permission",
                EntityRef("permission", permission_id),
                moved,
            )
        return perm

    async def delete_permission(self, permission_id: int) -> bool:
        """Delete a permission and, through the foreign keys, every grant of it.

        A policy change: every holder — through a group, directly, or on an
        object — loses it, so the policy generation is raised in the same
        transaction. Returns whether a permission was deleted.
        """
        async with self.db.transaction():
            await self._begin_policy_change()
            deleted = await self._perm_qs().filter(id=permission_id).delete()
            if deleted:
                await self._record(
                    "delete_permission",
                    EntityRef("permission", permission_id),
                    {},
                )
        return bool(deleted)

    async def grant_user_perm(self, user_id: int, codename: str, model_name: str):
        """Grant a permission to a user in EVERY tenant.

        The global half of the scope: ``tenant_id IS NULL``. Holding the same
        permission inside one organization is a different grant and does not
        satisfy this one, so the existence check is scoped too — otherwise a
        user with a single tenant-scoped grant would be treated as already
        holding it everywhere and the global grant would silently do nothing.
        """
        perm = await self._resolve_perm(codename, model_name)
        if perm is None:
            return
        existing = (
            await self._user_perm_qs()
            .filter(user_id=user_id, permission_id=perm.id, tenant_id=None)
            .first()
        )
        if existing is None:
            up = UserPermission(user_id=user_id, permission_id=perm.id)
            await up.save(db=self.db)
        await self._record(
            "grant_perm",
            EntityRef("user", user_id),
            {"codename": codename, "model": model_name},
        )
        # The user's effective permission set changed — drop their live sessions
        # so the new grant is reflected on the next request (sessions cache perms
        # at build_session_data() time and never re-check).
        await self._after_authorization_change(user_id)

    async def revoke_user_perm(self, user_id: int, codename: str, model_name: str):
        """Revoke a user's GLOBAL grant of a permission.

        Scoped to ``tenant_id IS NULL``, so it takes away the grant that applies
        everywhere and leaves the ones held inside individual tenants alone.
        Use :meth:`revoke_tenant_perm` for those. Without the predicate this
        call reached across every organization the user belongs to.
        """
        perm = await self._resolve_perm(codename, model_name)
        if perm is not None:
            await (
                self._user_perm_qs()
                .filter(user_id=user_id, permission_id=perm.id, tenant_id=None)
                .delete()
            )
        await self._record(
            "revoke_perm",
            EntityRef("user", user_id),
            {"codename": codename, "model": model_name},
        )
        # De-escalation: invalidate live sessions so the revoked permission stops
        # working immediately rather than lingering until session expiry.
        await self._after_authorization_change(user_id)

    async def grant_group_perm(self, group_id: int, codename: str, model_name: str):
        """Grant a permission to a group in EVERY tenant.

        Scoped like :meth:`grant_user_perm`: the global half of the scope.
        Every holder of the group — directly or by inheritance — carries the
        new permission from their next request: the policy generation — or,
        for an organization's own role, that organization's generation — is
        raised in the same transaction as the grant.
        """
        await self.grant_group_perms([GroupPermGrant(group_id, codename, model_name)])

    async def grant_group_perms(self, grants: list[GroupPermGrant]) -> None:
        """:meth:`grant_group_perm` for many grants, as ONE policy change.

        A grant naming a permission that does not exist is skipped, as the
        one-at-a-time form skips it. The rest are one transaction in a fixed
        number of statements however many there are: the permissions read
        once, the policy announced once (as narrowly as is true of every group
        involved — see :meth:`_begin_groups_policy_change`), the grant rows
        written by one INSERT that leaves an existing grant alone, and one
        audit row per grant asked for — the rows the one-at-a-time form
        writes — by one more.
        """
        perms = await self._permissions_named(
            {(g.model_name, g.codename) for g in grants}
        )
        await self._grant_resolved_group_perms(
            [
                (grant, perms[(grant.model_name, grant.codename)])
                for grant in grants
                if (grant.model_name, grant.codename) in perms
            ]
        )

    async def _grant_resolved_group_perms(
        self, resolved: list[tuple[GroupPermGrant, Permission]]
    ) -> None:
        """The write half of :meth:`grant_group_perms`, for grants whose
        permissions are already read — one transaction, one policy change."""
        if not resolved:
            return
        async with self.db.transaction():
            groups = await self._begin_groups_policy_change(
                [grant.group_id for grant, _ in resolved]
            )
            rows = {(grant.group_id, perm.id): None for grant, perm in resolved}
            await self._group_perm_qs().bulk_create(
                [
                    GroupPermission(group_id=group_id, permission_id=perm_id)
                    for group_id, perm_id in rows
                ],
                ignore_conflicts=True,
            )
            await self._record_many(
                [
                    ActivityRecord(
                        "grant_perm",
                        EntityRef("group", grant.group_id),
                        {"codename": grant.codename, "model": grant.model_name},
                        tenant=_row_scope(groups[grant.group_id])
                        if grant.group_id in groups
                        else None,
                    )
                    for grant, _ in resolved
                ]
            )

    async def ensure_group_perms(
        self,
        grants: list[GroupPermGrant],
        *,
        permissions: dict[tuple[str, str], Permission] | None = None,
    ) -> list[GroupPermGrant]:
        """The grants in ``grants`` that are not held yet, granted. Idempotent.

        The provisioning form of :meth:`grant_group_perms`, as
        :meth:`ensure_groups` is of :meth:`create_group`. A grant is a policy
        change — it raises the generation every holder's session is checked
        against, and it is audited as asked for — so a catalog provisioned at
        every startup must not re-ask for what it already holds: an
        application whose role grants were all in place wrote one audit row
        per grant and re-materialised every role holder's session on every
        boot. One read finds the global grants already held (a permission that
        does not exist is skipped, as :meth:`grant_group_perms` skips it);
        when nothing is missing that is the only statement, and nothing is
        announced or audited.

        ``permissions`` — the ``(model_name, codename)`` → Permission map
        :meth:`ensure_permissions` returned — spares the read when the caller
        has just ensured them.

        Returns the grants it made.
        """
        perms = (
            permissions
            if permissions is not None
            else await self._permissions_named(
                {(g.model_name, g.codename) for g in grants}
            )
        )
        wanted: dict[tuple[int, int], tuple[GroupPermGrant, Permission]] = {}
        for grant in grants:
            perm = perms.get((grant.model_name, grant.codename))
            if perm is not None:
                wanted.setdefault((grant.group_id, perm.id), (grant, perm))
        if not wanted:
            return []
        held = set(
            await self._group_perm_qs()
            .filter(
                group_id__in=sorted({group_id for group_id, _ in wanted}),
                permission_id__in=sorted({perm_id for _, perm_id in wanted}),
                tenant_id__isnull=True,
            )
            .values_list("group_id", "permission_id")
            .all()
        )
        missing = [pair for key, pair in wanted.items() if key not in held]
        await self._grant_resolved_group_perms(missing)
        return [grant for grant, _ in missing]

    async def revoke_group_perm(self, group_id: int, codename: str, model_name: str):
        """Revoke a group's GLOBAL grant of a permission.

        The counterpart of :meth:`grant_group_perm`, scoped the same way. Every
        holder of the group loses the permission on their next request — the
        live sessions that froze it are re-materialized through the generation
        :meth:`grant_group_perm` raises, raised in the same transaction as the
        delete.
        """
        perm = await self._resolve_perm(codename, model_name)
        if perm is None:
            return
        async with self.db.transaction():
            await self._begin_group_policy_change(group_id)
            await (
                self._group_perm_qs()
                .filter(group_id=group_id, permission_id=perm.id, tenant_id=None)
                .delete()
            )
            await self._record(
                "revoke_perm",
                EntityRef("group", group_id),
                {"codename": codename, "model": model_name},
                tenant=await self._group_scope(group_id),
            )

    async def add_user_to_group(self, user_id: int, group_id: int):
        """Add a user to a group globally (the membership applies in every tenant).

        For a membership that applies only inside one organization, use
        ``grant_role(user_id, group, tenant=TenantKey(...))``.
        """
        await self._refuse_site_wide_org_role(group_id, group_id)
        existing = (
            await self._user_group_qs()
            .filter(user_id=user_id, group_id=group_id, tenant_id=None)
            .first()
        )
        if existing is None:
            ug = UserGroup(user_id=user_id, group_id=group_id)
            await ug.save(db=self.db)
        await self._record(
            "add_to_group",
            EntityRef("user", user_id),
            {"group_id": group_id},
        )
        # Group membership drives is_staff/is_superuser/perms in the session
        # snapshot — invalidate live sessions so the change (escalation OR later
        # de-escalation) is picked up on the next request, not at expiry.
        await self._after_authorization_change(user_id)

    async def remove_user_from_group(self, user_id: int, group_id: int):
        """Remove a user's GLOBAL membership of a group.

        Tenant-scoped memberships are untouched; revoke those with
        ``revoke_role(user_id, group, tenant=TenantKey(...))``.
        """
        await (
            self._user_group_qs()
            .filter(user_id=user_id, group_id=group_id, tenant_id=None)
            .delete()
        )
        await self._record(
            "remove_from_group",
            EntityRef("user", user_id),
            {"group_id": group_id},
        )
        # SECURITY (live de-escalation): removing a user from a privileged group
        # (e.g. "superuser"/"staff") must revoke their EXISTING sessions now.
        # Sessions freeze group membership at login; without this the demoted
        # admin keeps full access until the 24h session expiry or a manual
        # logout. invalidate_user_sessions() bumps the auth epoch AND fires every
        # registered store hook (real invalidation).
        await self._after_authorization_change(user_id)

    def _group_qs(self) -> QuerySet:
        """Group QuerySet bound to self.db."""
        return authority_objects(Group, PermissionChecker).using(self.db)

    async def _group_scope(self, group_id: int) -> TenantKey | None:
        """The tenant (kind and id) that owns ``group_id`` (an organization's
        role), or None for a site-wide group — the trail a change to the group
        belongs in."""
        group = await self._group_qs().filter(id=group_id).first()
        return None if group is None else _row_scope(group)

    def _user_group_qs(self) -> QuerySet:
        """UserGroup QuerySet bound to self.db."""
        return authority_objects(UserGroup, PermissionChecker).using(self.db)

    async def _memberships_in_scope(self, user_id: int, tenant: TenantKey | None):
        """Direct UserGroup rows for a user in one scope, groups pre-loaded.

        ``tenant`` None means the global scope only; a tenant (kind and id)
        means that tenant's memberships PLUS the global ones, matching how
        permissions resolve under a tenant context. A membership granted in
        another kind of tenant sharing the id is not in scope.
        """
        qs = self._user_group_qs().select_related("group_id").filter(user_id=user_id)
        # The scope is the database's WHERE, not a filter over every one of
        # the user's memberships in every tenant: a member of many
        # organizations would otherwise load all of them to keep one.
        if tenant is None:
            rows = await qs.filter(tenant_id=None).all()
        else:
            rows = await qs.filter(Q(tenant_id=None) | _scope_q(tenant)).all()
        # A site-wide grant of an organization role counts nowhere; see
        # _SCOPED_GRANT_SEED.
        return [m for m in rows if _grant_counts(_row_scope(m), m.group_id)]

    async def get_user_groups(self, user_id: int) -> list[Group]:
        """Get the GLOBAL groups a user belongs to (direct membership only).

        Returns list of Group model instances ordered by priority, most
        urgent first (the LOWEST number: the platform's priority rule).
        Tenant-scoped roles are excluded; read those with
        ``get_user_group_names(user_id, tenant=TenantKey(...))``.
        """
        memberships = await self._memberships_in_scope(user_id, None)
        groups = [m.group_id for m in memberships if m.group_id is not None]
        groups.sort(key=lambda g: g.priority)
        return groups

    async def get_user_group_names(
        self, user_id: int, tenant: TenantKey | None = None
    ) -> list[str]:
        """Get a user's role names in one scope.

        ``tenant`` None returns the global role names; a tenant (kind and id)
        returns the global names plus that tenant's names. Sorted and
        deduplicated, so a role name owned both globally and by the tenant
        appears once. Use for storing in session data.
        """
        memberships = await self._memberships_in_scope(user_id, tenant)
        names = {m.group_id.name for m in memberships if m.group_id is not None}
        return sorted(names)

    async def get_user_roles_by_tenant(
        self, user_id: int
    ) -> dict[TenantKey | None, list[str]]:
        """Map every scope the user holds roles in to that scope's role names.

        The ``None`` key holds the global roles. Each tenant key (kind and id)
        holds only the roles granted inside that tenant (global roles are NOT
        merged in, so the caller can materialize one session entry per
        organization without duplicating the global set). Organization 7 and
        plain tenant 7 are two keys.
        """
        memberships = (
            await self._user_group_qs()
            .select_related("group_id")
            .filter(user_id=user_id)
            .all()
        )
        by_scope: dict[TenantKey | None, set[str]] = {}
        for m in memberships:
            scope = _row_scope(m)
            if not _grant_counts(scope, m.group_id):
                continue
            by_scope.setdefault(scope, set()).add(m.group_id.name)
        return {scope: sorted(names) for scope, names in by_scope.items()}

    async def roles_and_scoped_permissions(
        self, user_id: int, *, permissions_in: TenantKey | None = None
    ) -> ScopedAuthorization:
        """Every role the user holds, and their permissions in ONE tenant.

        This is what materializing a session needs and it is one statement.
        Asked separately, the same answer costs three: the role read, and the
        two halves — direct grants and group grants through the role tree — of
        the scoped effective-permission computation. They are one query here
        because they are one question, asked once per login, and the three
        round trips were three times the latency of the answer.

        ``permissions_in`` is the tenant (kind and id) the permissions are
        computed inside; ``None`` means roles only, and is what a caller passes
        when there is no tenant to compute them for or when the user's roles
        already grant everything. It is deliberately not "compute the global
        set": that set is what :meth:`_get_all_permissions` outside any context
        returns, and a session has already resolved it before it reaches a
        tenant.

        The scoping rules are the ones ``_get_all_permissions`` applies under a
        tenant context, restated in SQL rather than re-derived: the tenant's
        grants plus the global ones, with the role tree seeded from the same
        two scopes, so a role held inside one organization never widens what
        the user may do in another — nor in a plain tenant sharing its id.

        Nothing here is memoized. The caller is a login, which runs once and
        whose whole purpose is to read state it does not already have.
        """
        rows = await self.db.query(
            f"{_SCOPED_ROLE_TREE}"
            "SELECT 'role'::text AS kind, ug.tenant_kind::text AS scope_kind, "
            "       ug.tenant_id AS scope_id, "
            "       g.name AS codename, NULL::text AS model_name "
            "  FROM hyper_user_groups ug "
            "  JOIN hyper_groups g ON g.id = ug.group_id "
            " WHERE ug.user_id = $1 "
            "   AND (ug.tenant_id IS NOT NULL OR g.org_rank IS NULL) "
            "UNION ALL "
            "SELECT 'perm'::text, NULL::text, NULL::bigint, p.codename, p.model_name "
            "  FROM hyper_permissions p "
            "  JOIN hyper_user_permissions up ON p.id = up.permission_id "
            " WHERE $3::bigint IS NOT NULL AND up.user_id = $1 "
            "   AND (up.tenant_id IS NULL OR "
            "        (up.tenant_kind = $2::text AND up.tenant_id = $3::bigint)) "
            "UNION ALL "
            "SELECT 'perm'::text, NULL::text, NULL::bigint, p.codename, p.model_name "
            "  FROM hyper_permissions p "
            "  JOIN hyper_group_permissions gp ON p.id = gp.permission_id "
            " WHERE $3::bigint IS NOT NULL "
            "   AND gp.group_id IN (SELECT id FROM role_tree) "
            "   AND (gp.tenant_id IS NULL OR "
            "        (gp.tenant_kind = $2::text AND gp.tenant_id = $3::bigint))",
            user_id,
            *tenant_key_params(permissions_in),
        )
        by_scope: dict[TenantKey | None, set[str]] = {}
        permissions: set[str] = set()
        for row in rows:
            if row["kind"] == "role":
                scope = TenantKey.stored(row["scope_kind"], row["scope_id"])
                by_scope.setdefault(scope, set()).add(row["codename"])
            else:
                permissions.add(f"{row['model_name']}.{row['codename']}")
        return ScopedAuthorization(
            roles_by_scope={scope: sorted(names) for scope, names in by_scope.items()},
            permissions=frozenset(permissions),
        )

    async def is_in_group(
        self, user_id: int, group_name: str, tenant: TenantKey | None = None
    ) -> bool:
        """Check if a user holds a named role in one scope (direct membership).

        ``tenant`` None checks the global scope only; a tenant (kind and id)
        also accepts a role granted inside that tenant.
        """
        memberships = await self._memberships_in_scope(user_id, tenant)
        return any(
            m.group_id is not None and m.group_id.name == group_name
            for m in memberships
        )

    async def get_group_by_name(
        self, name: str, tenant: TenantKey | None = None
    ) -> Group | None:
        """Get a group by name within one scope (global when ``tenant`` is None).

        Names are unique per scope — the owning tenant's kind and id — so this
        resolves at most one row.
        """
        return await self._group_qs().filter(_scope_q(tenant), name=name).first()

    async def grant_role(
        self, user_id: int, group: Group | int | str, tenant: TenantKey | None = None
    ) -> UserGroup | None:
        """Grant a user a role, globally or inside one tenant (kind and id).

        ``group`` may be a ``Group`` instance, a group id, or a group name
        resolved in the target scope. Returns the membership row (existing or
        new), or None when a name does not resolve in that scope. Idempotent.
        """
        group_id = await self._resolve_group_id(group, tenant)
        if group_id is None:
            return None
        if tenant is None:
            await self._refuse_site_wide_org_role(group, group_id)
        existing = (
            await self._user_group_qs()
            .filter(_scope_q(tenant), user_id=user_id, group_id=group_id)
            .first()
        )
        if existing is None:
            existing = UserGroup(
                user_id=user_id, group_id=group_id, **_scope_columns(tenant)
            )
            await existing.save(db=self.db)
        await self._record(
            "grant_role",
            EntityRef("user", user_id),
            {"group_id": group_id, **_scope_detail(tenant)},
            tenant=tenant,
        )
        # Roles drive the session's frozen group/permission snapshot — drop the
        # user's live sessions so the new role applies on the next request.
        await self._after_authorization_change(user_id)
        return existing

    async def grant_roles(
        self, user_id: int, groups: list[Group], tenant: TenantKey | None = None
    ) -> None:
        """:meth:`grant_role` for several roles of ONE user in one scope.

        The groups are rows the caller already resolved, so nothing is read:
        one INSERT writes the memberships the user does not hold yet (an
        existing one is left alone), one INSERT writes a ``grant_role`` audit
        row per role — the rows the one-at-a-time form writes — and the user's
        authorization change is announced once. A site-wide grant of an
        organization role is refused, by name, before anything is written.
        """
        if not groups:
            return
        if tenant is None:
            for group in groups:
                await self._refuse_site_wide_org_role(group, group.id)
        columns = _scope_columns(tenant)
        await self._user_group_qs().bulk_create(
            [
                UserGroup(user_id=user_id, group_id=group_id, **columns)
                for group_id in dict.fromkeys(group.id for group in groups)
            ],
            ignore_conflicts=True,
        )
        detail = _scope_detail(tenant)
        await self._record_many(
            [
                ActivityRecord(
                    "grant_role",
                    EntityRef("user", user_id),
                    {"group_id": group.id, **detail},
                    tenant=tenant,
                )
                for group in groups
            ]
        )
        await self._after_authorization_change(user_id)

    async def revoke_role(
        self, user_id: int, group: Group | int | str, tenant: TenantKey | None = None
    ) -> None:
        """Revoke a user's role in one scope (global when ``tenant`` is None).

        A role revoked inside one tenant leaves the user's global roles and
        their roles in other tenants — another kind sharing the id included —
        untouched.
        """
        group_id = await self._resolve_group_id(group, tenant)
        if group_id is None:
            return
        await (
            self._user_group_qs()
            .filter(_scope_q(tenant), user_id=user_id, group_id=group_id)
            .delete()
        )
        await self._record(
            "revoke_role",
            EntityRef("user", user_id),
            {"group_id": group_id, **_scope_detail(tenant)},
            tenant=tenant,
        )
        # De-escalation must reach existing sessions immediately, not at expiry.
        await self._after_authorization_change(user_id)

    async def purge_tenant(self, tenant: TenantKey) -> int:
        """Delete every RBAC row scoped to one tenant — the tenant is being deleted.

        The role grants, user and group permission grants made inside it, and
        the groups (roles) it owns with their grants — matched by the tenant's
        kind AND id, so purging organization 7 leaves plain tenant 7's grants
        alone. Global rows — templates, site-wide grants — are untouched. One
        policy-generation bump in this checker's transaction reaches every
        session that held any of it, and one audit row records the count. The
        audit trail itself is kept: it is the record that the tenant existed
        and who removed it.

        Returns how many rows were deleted.
        """
        if not isinstance(tenant, TenantKey):
            raise TypeError(f"tenant must be a TenantKey, got {tenant!r}")
        await self._begin_policy_change()
        scope = _scope_q(tenant)
        owned = list(
            await self._group_qs().filter(scope).values_list("id", flat=True).all()
        )
        removed = await self._user_group_qs().filter(scope).delete()
        removed += await self._user_perm_qs().filter(scope).delete()
        removed += await self._group_perm_qs().filter(scope).delete()
        if owned:
            removed += await self._user_group_qs().filter(group_id__in=owned).delete()
            removed += await self._group_perm_qs().filter(group_id__in=owned).delete()
            removed += await self._group_qs().filter(id__in=owned).delete()
        await self._record(
            "purge_tenant",
            EntityRef("tenant", (tenant.kind.value, tenant.tenant_id)),
            {**_scope_detail(tenant), "rows": removed},
            tenant=tenant,
        )
        return removed

    async def _refuse_site_wide_org_role(
        self, group: Group | int | str, group_id: int
    ) -> None:
        """Refuse a site-wide grant of an organization role.

        It would grant nothing — every role-tree seed leaves such grants out —
        so recording it would be a grant that silently does not work.
        """
        row = (
            group
            if isinstance(group, Group)
            else await self._group_qs().filter(id=group_id).first()
        )
        if row is not None and row.org_rank is not None:
            raise OrgRoleScopeError(
                f"{row.name!r} is an organization role; it is granted inside an "
                f"organization (tenant=TenantKey.org(<org id>)), never site-wide. "
                f"A site-wide role needs a group of its own."
            )

    async def _resolve_group_id(
        self, group: Group | int | str, tenant: TenantKey | None
    ) -> int | None:
        """Resolve a Group instance, id, or scope-local name to a group id."""
        if isinstance(group, Group):
            return group.id
        if isinstance(group, int):
            return group
        found = await self.get_group_by_name(group, tenant=tenant)
        return found.id if found is not None else None

    # ── User management ──────────────────────────────────────────────────

    def _user_qs(self) -> QuerySet:
        """User QuerySet bound to self.db for all ORM operations."""
        return authority_objects(User, PermissionChecker).using(self.db)

    async def set_global_role(self, user_id: int, role: str, granted: bool) -> None:
        """Grant or revoke a site-wide privilege — the ONE writer for one.

        "Is this caller staff" is answered by the RBAC role, because that is
        what ``SessionUser.is_staff`` is derived from and therefore what every
        guard, REST permission and template flag reads. The
        ``hyper_users.is_staff`` / ``is_superuser`` columns are the
        denormalization the admin's login gate and list display use, and they
        are written HERE, by the same call that writes the role, so a reader of
        either gets the same answer.

        They used to be written independently — a user form setting the column,
        a bulk action setting the role — and nothing kept them equal afterwards,
        so unchecking the box left the role in place and the user passed
        ``Require.staff()`` again at their next login. ``ensure_group`` makes
        the write total: an application whose roles predate the grant still gets
        one rather than a silent no-op. Membership goes through
        ``add_user_to_group`` / ``remove_user_from_group``, so the audit row and
        the live-session invalidation happen exactly as they always did.

        ``role`` outside ``GLOBAL_ROLE_COLUMNS`` is granted without a column,
        which is the correct answer for a role that has no denormalization.
        """
        await self.set_global_roles(user_id, [role], granted)

    async def set_global_roles(
        self, user_id: int, roles: list[str], granted: bool
    ) -> None:
        """:meth:`set_global_role` for several site-wide roles of ONE user.

        One transaction in a fixed number of statements however many roles:
        the groups ensured by one read (plus their creation, the first time),
        the memberships written — or deleted — by one statement, one audit row
        per role (``add_to_group`` / ``remove_from_group``, the rows
        :meth:`add_user_to_group` and :meth:`remove_user_from_group` write) by
        one INSERT, every denormalized column by one UPDATE, and the user's
        authorization change announced once, after COMMIT. The role and its
        column are written together, so no reader sees one without the other.
        """
        names = list(dict.fromkeys(roles))
        if not names:
            return
        found = await self.ensure_groups([GroupSpec(name) for name in names])
        groups = [found[(name, None)] for name in names]
        columns = {
            GLOBAL_ROLE_COLUMNS[name]: granted
            for name in names
            if name in GLOBAL_ROLE_COLUMNS
        }
        async with self.db.transaction():
            if granted:
                for group in groups:
                    await self._refuse_site_wide_org_role(group, group.id)
                await self._user_group_qs().bulk_create(
                    [UserGroup(user_id=user_id, group_id=g.id) for g in groups],
                    ignore_conflicts=True,
                )
            else:
                await (
                    self._user_group_qs()
                    .filter(
                        user_id=user_id,
                        group_id__in=[g.id for g in groups],
                        tenant_id=None,
                    )
                    .delete()
                )
            await self._record_many(
                [
                    ActivityRecord(
                        "add_to_group" if granted else "remove_from_group",
                        EntityRef("user", user_id),
                        {"group_id": group.id},
                        tenant=None,
                    )
                    for group in groups
                ]
            )
            if columns:
                await self._user_qs().filter(id=user_id).update(**columns)
            await self._after_authorization_change(user_id)

    async def set_global_role_many(
        self, user_ids: list[int], role: str, granted: bool
    ) -> list[int]:
        """:meth:`set_global_role` for many users, in a fixed number of statements.

        One transaction: the memberships are written (or deleted) by one
        statement, the audit rows by one, the denormalized column by one, and
        the users' epochs by one after COMMIT — however many users there are.
        Returns the ids whose membership actually changed, in the order given;
        a user who already held (or lacked) the role is left alone and not
        announced.
        """
        ids = list(dict.fromkeys(int(uid) for uid in user_ids))
        if not ids:
            return []
        group = await self.ensure_group(role)
        column = GLOBAL_ROLE_COLUMNS.get(role)
        async with self.db.transaction():
            if granted:
                rows = await self.db.query(
                    "INSERT INTO hyper_user_groups (user_id, group_id, tenant_id) "
                    "SELECT uid, $2, NULL FROM unnest($1::bigint[]) AS uid "
                    "ON CONFLICT DO NOTHING RETURNING user_id",
                    ids,
                    group.id,
                )
            else:
                rows = await self.db.query(
                    "DELETE FROM hyper_user_groups "
                    "WHERE user_id = ANY($1::bigint[]) AND group_id = $2 "
                    "AND tenant_id IS NULL RETURNING user_id",
                    ids,
                    group.id,
                )
            changed_set = {row["user_id"] for row in rows}
            changed = [uid for uid in ids if uid in changed_set]
            if changed:
                await record_activities(
                    [
                        ActivityRecord(
                            "add_to_group" if granted else "remove_from_group",
                            EntityRef("user", uid),
                            {"group_id": group.id},
                            tenant=None,
                        )
                        for uid in changed
                    ],
                    actor=self._actor,
                    db=self.db,
                )
            if column is not None:
                await self._user_qs().filter(id__in=ids).update(**{column: granted})
            for uid in changed:
                await self._after_authorization_change(uid)
        return changed

    async def set_active(self, user_id: int, active: bool) -> bool:
        """Activate or deactivate an account — the one writer of ``is_active``.

        Returns whether the flag changed. A change is audited and ends the
        user's live sessions, so a deactivated account stops acting on its next
        request rather than at session expiry; setting the value it already
        holds writes nothing and announces nothing.
        """
        return bool(await self.set_active_many([user_id], active))

    async def set_active_many(self, user_ids: list[int], active: bool) -> list[int]:
        """:meth:`set_active` for many users: one UPDATE, one audit row per
        user whose flag moved, their epochs raised after the write. Returns the
        ids that changed, in the order given."""
        ids = list(dict.fromkeys(int(uid) for uid in user_ids))
        if not ids:
            return []
        async with self.db.transaction():
            rows = await (
                self._user_qs()
                .filter(id__in=ids)
                .exclude(is_active=active)
                .update(is_active=active, returning=["id"])
            )
            moved = {row["id"] for row in rows}
            changed = [uid for uid in ids if uid in moved]
            if changed:
                await record_activities(
                    [
                        ActivityRecord(
                            "activate_user" if active else "deactivate_user",
                            EntityRef("user", uid),
                            {"is_active": active},
                            tenant=None,
                        )
                        for uid in changed
                    ],
                    actor=self._actor,
                    db=self.db,
                )
            for uid in changed:
                await self._after_authorization_change(uid)
        return changed

    async def create_user(
        self,
        username: str,
        password: str,
        email: str = "",
        is_staff: bool = False,
        is_superuser: bool = False,
        first_name: str = "",
        last_name: str = "",
    ) -> User:
        """Create a new user via ORM. Returns the User model instance.

        ``is_staff`` / ``is_superuser`` are requests for a site-wide privilege,
        so they are granted as RBAC roles through :meth:`set_global_role` rather
        than written only as columns — a user created with the column alone
        holds no role, and every gate that reads the role (which is all of them
        outside this row) says they are not staff.

        The password is a password somebody chose — a person at a registration
        form, an operator's configured admin password, a seed — so it goes
        through :meth:`User.set_password`, the one verb that validates and
        hashes: a password the validators refuse raises
        ``PasswordValidationError`` (a 400 naming every problem) and no row is
        written.
        """
        user = User(
            username=username,
            email=email,
            first_name=first_name,
            last_name=last_name,
        )
        # Validated against the account it will belong to — after construction,
        # so the similarity check sees the canonical username and email.
        user.set_password(password)
        await user.save(db=self.db)
        roles = [
            role
            for role, wanted in (("staff", is_staff), ("superuser", is_superuser))
            if wanted
        ]
        if roles:
            await self.set_global_roles(user.id, roles, True)
            if is_staff:
                user.record_authority_write(is_staff=True)
            if is_superuser:
                user.record_authority_write(is_superuser=True)
        return user

    async def ensure_admin_user(
        self,
        username: str = "admin",
        password: str | None = None,
        email: str = "admin@example.com",
    ) -> User:
        """Get or create an admin user with staff+superuser RBAC groups.

        Idempotent — returns the existing user if one with this username exists.

        Password resolution (in order):
        1. Explicit ``password`` parameter
        2. ``HYPER_ADMIN_PASSWORD`` environment variable
        3. Random generated (printed to stdout so operator can record it)

        Used by seed files to ensure HyperAdmin panel access.
        """
        # Canonicalize the lookup key to match the NFKC-normalized value that
        # the write path (User.model_post_init) stores, so NFC/NFD spellings
        # of the same name resolve to the one account.
        existing = (
            await self._user_qs().filter(username=normalize_username(username)).first()
        )
        if existing is not None:
            return existing
        if password is None:
            password = get_setting("ADMIN_PASSWORD")
        if not password:
            # One the validators accept for this account: create_user applies
            # them, and a bare random token can resemble the name or email.
            password = random_password(PasswordSubject(username=username, email=email))
            logger.warning(
                "Generated admin password for '{username}': {password}  "
                "(set HYPER_ADMIN_PASSWORD env var to control this)",
                username=username,
                password=password,
            )
        # create_user grants both roles — memberships, audit rows and columns,
        # one transaction — so there is nothing left to add afterwards.
        return await self.create_user(
            username, password, email=email, is_staff=True, is_superuser=True
        )

    async def authenticate(
        self, username: str, password: str
    ) -> dict[str, str | int | bool | None] | None:
        """Authenticate a user by username and password.

        Returns a user info dict on success, None on failure. The typed form
        is :meth:`verify_credentials`, which this reads through.
        """
        user = await self.verify_credentials(username, password)
        return None if user is None else user.to_dict()

    async def verify_credentials(
        self, login: str, password: str, *, by: LoginField = LoginField.USERNAME
    ) -> User | None:
        """The active account ``login`` names, when ``password`` is its password.

        ``by`` says what ``login`` is: a username, an email address, or either
        (``USERNAME_OR_EMAIL``: one query matching both, the username match
        winning). Exactly ONE password verification runs on every path — an
        unknown name, an inactive account and an email two accounts share
        (which names nobody) each verify against a dummy hash — so the time a
        refusal takes does not say whether the account exists. ``None`` is
        every refusal.

        On success the hash is transparently upgraded when its parameters are
        stale (only over the hash this call verified, so a reset committed
        meanwhile is not overwritten) and ``last_login`` is written.
        """
        if not login:
            # An empty name matches every account that has no email address;
            # it names nobody.
            verify_password(password, _DUMMY_HASH)
            return None
        name = normalize_username(login)
        address = normalize_email(login)
        if by is LoginField.USERNAME:
            match = Q(username=name)
        elif by is LoginField.EMAIL:
            match = Q(email=address)
        else:
            match = Q(username=name) | Q(email=address)
        # bounded: two rows answer every question asked of the result — one
        # account, or an ambiguous address.
        candidates = (
            await self._user_qs()
            .filter(match, is_active=True)
            .order_by("id")
            .limit(3)
            .all()
        )
        user = _credential_owner(candidates, name, by)
        if user is None:
            # Constant-time: run a dummy verify to prevent user enumeration via timing
            verify_password(password, _DUMMY_HASH)
            return None

        if not verify_password(password, user.password_hash):
            return None

        # Transparent rehash if parameters upgraded — only over the hash this
        # login verified: a reset committed meanwhile must not be overwritten.
        if needs_rehash(user.password_hash):
            await (
                self._user_qs()
                .filter(id=user.id)
                .transition(
                    expect={"password_hash": user.password_hash},
                    set={"password_hash": hash_password(password)},
                )
            )

        # Only last_login: a whole-row write here restored the hash, is_active
        # and roles this login read, over any change committed meanwhile.
        user.last_login = _utc_now()
        await user.save(db=self.db, update_fields=["last_login"])
        return user

    async def get_user_by_id(
        self, user_id: int
    ) -> dict[str, str | int | bool | None] | None:
        """Fetch a user by ID. Returns dict (password_hash excluded by default) or None."""
        user = await self._user_qs().filter(id=user_id).first()
        if user is None:
            return None
        return user.to_dict()

    # ── Group management (with hierarchy) ───────────────────────────────

    async def create_group(
        self,
        name: str,
        parent_id: int | None = None,
        priority: int = DEFAULT_GROUP_PRIORITY,
        tenant: TenantKey | None = None,
        org_rank: int | None = None,
    ) -> Group:
        """Create a group/role. Returns the Group model instance.

        parent_id: inherit all permissions from the parent group chain. The
            parent may be a global role template, so a tenant-owned role can
            inherit a shared permission set.
        priority: LOWER = more authoritative when resolving conflicts (the
            platform's priority rule, as for jobs and tasks); default 100.
        tenant: None creates a global role; a tenant (kind and id) creates a
            role owned by that tenant, whose name only has to be unique within
            it.
        org_rank: set to make the group an ORGANIZATION role of that rank (the
            organization layer's role catalog); None keeps it a platform group.
            The kind and the name travel together: an organization role is
            named under ``ORG_ROLE_GROUP_PREFIX`` (``org:agent``) and a
            platform group never is — the table's CHECK refuses anything else.

        Raises:
            GroupKindError: A platform group was placed under an organization
                role (see :meth:`set_group_parent`).
        """
        if parent_id is not None:
            await self._refuse_platform_under_org_role(org_rank is None, parent_id)
        group = Group(
            name=name,
            parent_id=parent_id,
            priority=priority,
            org_rank=org_rank,
            **_scope_columns(tenant),
        )
        await group.save(db=self.db)
        await self._record(
            "create_group",
            EntityRef("group", group.id),
            {
                "name": name,
                "parent_id": parent_id,
                "priority": priority,
                **_scope_detail(tenant),
                "org_rank": org_rank,
            },
            tenant=tenant,
        )
        return group

    async def ensure_group(
        self, name: str, tenant: TenantKey | None = None, org_rank: int | None = None
    ) -> Group:
        """Get or create a group by name within one scope. Idempotent.

        Returns the existing group if one with this name already exists in the
        scope, otherwise creates a new one. Used by ``createsuperuser`` and
        ``hyper setup`` to ensure the global "staff" and "superuser" roles exist.
        """
        found = await self.ensure_groups([GroupSpec(name, tenant, org_rank)])
        return found[(name, tenant)]

    async def ensure_groups(
        self, specs: list[GroupSpec]
    ) -> dict[tuple[str, TenantKey | None], Group]:
        """:meth:`ensure_group` for many groups. Idempotent.

        One statement when they all exist. Otherwise the missing ones are
        created by one INSERT and recorded by one more — a ``create_group``
        audit row each, the row :meth:`create_group` writes — so a catalog of
        roles costs three statements the first time and one every time after.
        A group another writer creates between the read and the INSERT fails
        the INSERT on the scope's unique name, exactly as :meth:`create_group`
        does.

        Returns every group by ``(name, tenant)`` — the scope a
        :class:`TenantKey` (kind and id), None for a global group.
        """
        wanted: dict[tuple[str, TenantKey | None], GroupSpec] = {}
        for spec in specs:
            wanted.setdefault((spec.name, spec.tenant), spec)
        if not wanted:
            return {}
        scope: Q | None = None
        for tenant in {tenant for _, tenant in wanted}:
            one = _scope_q(tenant)
            scope = one if scope is None else scope | one
        rows = (
            await self._group_qs()
            .filter(scope, name__in=sorted({name for name, _ in wanted}))
            .all()
        )
        found: dict[tuple[str, TenantKey | None], Group] = {}
        for g in rows:
            key = (g.name, _row_scope(g))
            if key in wanted:
                found[key] = g
        missing = [spec for key, spec in wanted.items() if key not in found]
        if not missing:
            return found
        created = await self._group_qs().bulk_create(
            [
                Group(
                    name=spec.name,
                    org_rank=spec.org_rank,
                    **_scope_columns(spec.tenant),
                )
                for spec in missing
            ]
        )
        await self._record_many(
            [
                ActivityRecord(
                    "create_group",
                    EntityRef("group", group.id),
                    {
                        "name": group.name,
                        "parent_id": None,
                        "priority": group.priority,
                        **_scope_detail(_row_scope(group)),
                        "org_rank": group.org_rank,
                    },
                    tenant=_row_scope(group),
                )
                for group in created
            ]
        )
        for group in created:
            found[(group.name, _row_scope(group))] = group
        return found

    async def set_group_parent(self, group_id: int, parent_id: int | None):
        """Set or change a group's parent.

        Refuses a cycle, and refuses to place a platform group under an
        organization role (anywhere up the new parent's chain): the platform
        group's site-wide grants would otherwise carry the organization role's
        permissions outside every organization.

        Raises:
            HierarchyCycleError: The edge would close a cycle — the refusal the
                table's own guard gives any other writer.
            HierarchyDepthError: The new parent's chain is already at the
                hierarchy bound.
            ValueError: The group does not exist.
            GroupKindError: A platform group would inherit from an
                organization role.

        The whole change is one transaction that raises the policy generation
        FIRST: the generation row's lock is held from before the ancestor check
        to COMMIT, so two concurrent re-parents run one after the other and the
        second checks against the first's committed edge instead of both
        passing the check and closing a cycle between them. Every holder of the
        group and its descendants re-materializes on their next request.
        """
        async with self.db.transaction():
            await self._begin_policy_change()
            if parent_id is not None:
                ancestors = await self.get_role_ancestors(parent_id)
                if group_id in ancestors:
                    raise HierarchyCycleError(
                        f"group {group_id} is already an ancestor of group "
                        f"{parent_id}; the edge would close a cycle",
                        sqlstate=HIERARCHY_CYCLE_SQLSTATE,
                        constraint_name=_GROUP_HIERARCHY_CONSTRAINT,
                    )
                child = await self._group_qs().filter(id=group_id).first()
                if child is None:
                    raise ValueError(f"group {group_id} does not exist")
                await self._refuse_platform_under_org_role(
                    child.org_rank is None, parent_id, ancestors
                )
            await self._group_qs().filter(id=group_id).update(parent_id=parent_id)
            await self._record(
                "set_parent",
                EntityRef("group", group_id),
                {"parent_id": parent_id},
            )

    async def update_group(
        self,
        group_id: int,
        *,
        name: str,
        priority: int,
        rate_limit_tier: str,
    ) -> Group:
        """Rename a group or change its priority or rate-limit tier.

        A group's name is part of what it grants (``superuser`` and ``staff``
        are read by name, ``Require.role`` matches names), so the change is a
        policy change: one transaction that raises the policy generation, the
        row written, the audit line naming what moved. The kind, the tenant and
        the parent are not changed here — :meth:`set_group_parent` owns the
        parent, and the kind and scope of a group are fixed at creation.

        Raises:
            ValueError: The group does not exist.
        """
        async with self.db.transaction():
            await self._begin_policy_change()
            group = await self._group_qs().filter(id=group_id).first()
            if group is None:
                raise ValueError(f"group {group_id} does not exist")
            before = {
                "name": group.name,
                "priority": group.priority,
                "rate_limit_tier": group.rate_limit_tier,
            }
            after = {
                "name": name,
                "priority": priority,
                "rate_limit_tier": rate_limit_tier,
            }
            moved = {key: value for key, value in after.items() if before[key] != value}
            if moved:
                await self._group_qs().filter(id=group_id).update(**moved)
                group.name = name
                group.priority = priority
                group.rate_limit_tier = rate_limit_tier
                await self._record(
                    "update_group",
                    EntityRef("group", group_id),
                    moved,
                    tenant=_row_scope(group),
                )
        return group

    async def delete_group(self, group_id: int) -> bool:
        """Delete a group, its grants and memberships (the foreign keys
        cascade) and, through ``SET NULL``, its children's parent link.

        A policy change: the generation is raised in the same transaction, so
        every holder of the group — directly or by inheritance — loses what it
        granted on their next request. Returns whether a group was deleted.
        """
        async with self.db.transaction():
            await self._begin_policy_change()
            deleted = await self._group_qs().filter(id=group_id).delete()
            if deleted:
                await self._record("delete_group", EntityRef("group", group_id))
        return bool(deleted)

    async def _refuse_platform_under_org_role(
        self,
        child_is_platform: bool,
        parent_id: int,
        ancestors: list[int] | None = None,
    ) -> None:
        """Refuse an edge that would give a platform group an organization-role
        ancestor. ``ancestors`` is the parent's chain (itself included) when
        the caller already read it."""
        if not child_is_platform:
            return
        chain = (
            ancestors
            if ancestors is not None
            else await self.get_role_ancestors(parent_id)
        )
        org_roles = (
            await self._group_qs()
            .filter(id__in=chain, org_rank__isnull=False)
            .order_by("id")
            .all()
        )
        if org_roles:
            raise GroupKindError(
                f"a platform group may not inherit from an organization role; "
                f"parent {parent_id} is or descends from {org_roles[0].name!r}. "
                f"Give the platform group a platform parent, or grant the "
                f"organization role inside the organization."
            )

    async def get_role_ancestors(self, group_id: int) -> list[int]:
        """The group and every ancestor, nearest first.

        Raises:
            HierarchyCycleError: The chain is a loop — written past the table's
                guard (before it existed, or with triggers off). The walk ends
                at the first repeat rather than running to the statement
                timeout, and says so instead of answering with part of a loop.
            HierarchyDepthError: The chain is longer than the hierarchy bound.
        """
        rows = await self.db.query(_GROUP_ANCESTORS_SQL, group_id)
        chain: list[int] = []
        for row in rows:
            if row["is_cycle"]:
                raise HierarchyCycleError(
                    f"the parent chain of group {group_id} is a cycle: group "
                    f"{row['id']} is its own ancestor",
                    sqlstate=HIERARCHY_CYCLE_SQLSTATE,
                    constraint_name=_GROUP_HIERARCHY_CONSTRAINT,
                )
            chain.append(row["id"])
        if rows and rows[-1]["parent_id"] is not None:
            raise HierarchyDepthError(
                f"the parent chain of group {group_id} is deeper than "
                f"{HIERARCHY_MAX_DEPTH} levels",
                sqlstate=HIERARCHY_DEPTH_SQLSTATE,
                constraint_name=_GROUP_HIERARCHY_CONSTRAINT,
            )
        return chain

    async def get_group_children(self, group_id: int) -> list[Group]:
        """Get direct child groups ordered by priority, most urgent (lowest
        number) first."""
        return (
            await self._group_qs()
            .filter(parent_id=group_id)
            .order_by("priority", "id")
            .all()
        )

    # ── Object-level permissions ──────────────────────────────────────────

    async def has_object_perm(
        self, user, perm: str, model_name: str, object_id: str
    ) -> bool:
        """Check if user has permission on a specific object.

        Resolution order:
        1. Superuser bypass
        2. Model-level perm (grants access to ALL objects)
        3. Direct user object perm
        4. Group object perm (with hierarchy)
        """
        if not user.is_active:
            return False
        if _is_superuser(user):
            return True

        # Model-level perm grants access to all objects
        if await self.has_perm(user, perm, model_name):
            return True

        user_id = _user_pk(user)
        if user_id is None:
            return False

        # Use cached role tree instead of re-executing CTE
        role_tree = await self._get_role_tree(user)
        if role_tree:
            placeholders = ", ".join(f"${i + 5}" for i in range(len(role_tree)))
            row = await self.db.query_one(
                "SELECT 1 FROM hyper_object_permissions op "
                "JOIN hyper_permissions p ON op.permission_id = p.id "
                "WHERE p.codename = $2 AND op.object_model = $3 AND op.object_id = $4 "
                f"AND (op.user_id = $1 OR op.group_id IN ({placeholders})) LIMIT 1",
                user_id,
                perm,
                model_name,
                str(object_id),
                *role_tree,
            )
        else:
            row = await self.db.query_one(
                "SELECT 1 FROM hyper_object_permissions op "
                "JOIN hyper_permissions p ON op.permission_id = p.id "
                "WHERE p.codename = $2 AND op.object_model = $3 AND op.object_id = $4 "
                "AND op.user_id = $1 LIMIT 1",
                user_id,
                perm,
                model_name,
                str(object_id),
            )
        return row is not None

    async def grant_object_perm(
        self,
        codename: str,
        model_name: str,
        object_id: str,
        user_id: int | None = None,
        group_id: int | None = None,
    ):
        """Grant a permission on a specific object to a user or group."""
        if user_id is not None:
            await self.db.execute(
                "INSERT INTO hyper_object_permissions (user_id, permission_id, object_model, object_id) "
                "SELECT $1, p.id, $5, $4 FROM hyper_permissions p "
                "WHERE p.codename = $2 AND p.model_name = $3 "
                "ON CONFLICT DO NOTHING",
                user_id,
                codename,
                model_name,
                str(object_id),
                model_name,
            )
        elif group_id is not None:
            await self.db.execute(
                "INSERT INTO hyper_object_permissions (group_id, permission_id, object_model, object_id) "
                "SELECT $1, p.id, $5, $4 FROM hyper_permissions p "
                "WHERE p.codename = $2 AND p.model_name = $3 "
                "ON CONFLICT DO NOTHING",
                group_id,
                codename,
                model_name,
                str(object_id),
                model_name,
            )
        await self._record(
            "grant_object_perm",
            EntityRef("object", (model_name, str(object_id))),
            {
                "codename": codename,
                "model": model_name,
                "user_id": user_id,
                "group_id": group_id,
            },
        )

    async def revoke_object_perm(
        self,
        codename: str,
        model_name: str,
        object_id: str,
        user_id: int | None = None,
        group_id: int | None = None,
    ):
        """Revoke a permission on a specific object."""
        if user_id is not None:
            await self.db.execute(
                "DELETE FROM hyper_object_permissions WHERE user_id = $1 "
                "AND permission_id = (SELECT id FROM hyper_permissions WHERE codename = $2 AND model_name = $3) "
                "AND object_model = $3 AND object_id = $4",
                user_id,
                codename,
                model_name,
                str(object_id),
            )
        elif group_id is not None:
            await self.db.execute(
                "DELETE FROM hyper_object_permissions WHERE group_id = $1 "
                "AND permission_id = (SELECT id FROM hyper_permissions WHERE codename = $2 AND model_name = $3) "
                "AND object_model = $3 AND object_id = $4",
                group_id,
                codename,
                model_name,
                str(object_id),
            )
        await self._record(
            "revoke_object_perm",
            EntityRef("object", (model_name, str(object_id))),
            {
                "codename": codename,
                "model": model_name,
                "user_id": user_id,
                "group_id": group_id,
            },
        )

    async def get_objects_with_perm(
        self, user, codename: str, model_name: str
    ) -> list[str]:
        """Get all object IDs the user has a specific permission on."""
        user_id = _user_pk(user)
        if user_id is None:
            return []
        role_tree = await self._get_role_tree(user)
        if role_tree:
            placeholders = ", ".join(f"${i + 4}" for i in range(len(role_tree)))
            rows = await self.db.query(
                "SELECT DISTINCT op.object_id FROM hyper_object_permissions op "
                "JOIN hyper_permissions p ON op.permission_id = p.id "
                "WHERE p.codename = $2 AND op.object_model = $3 "
                f"AND (op.user_id = $1 OR op.group_id IN ({placeholders}))",
                user_id,
                codename,
                model_name,
                *role_tree,
            )
        else:
            rows = await self.db.query(
                "SELECT DISTINCT op.object_id FROM hyper_object_permissions op "
                "JOIN hyper_permissions p ON op.permission_id = p.id "
                "WHERE p.codename = $2 AND op.object_model = $3 AND op.user_id = $1",
                user_id,
                codename,
                model_name,
            )
        return [r["object_id"] if isinstance(r, dict) else r[0] for r in rows]

    # ── Conditional rules ─────────────────────────────────────────────────

    async def add_rule(
        self,
        codename: str,
        model_name: str,
        rule_type: str,
        rule_config: RuleConfig,
        group_id: int | None = None,
        user_id: int | None = None,
        priority: int = DEFAULT_GROUP_PRIORITY,
        is_deny: bool = False,
    ):
        """Add a conditional rule to a permission.

        ``rule_type`` must be registered (a built-in or
        :func:`register_rule_type`): a rule no evaluator can decide would deny
        everything as a deny rule and grant nothing as an allow rule, which is
        never what the caller meant, so it is refused here, by name.
        """
        if _RULE_EVALUATORS.get(rule_type) is None:
            raise ValueError(
                f"rule type {rule_type!r} is not registered; registered types: "
                f"{', '.join(sorted(_RULE_EVALUATORS.snapshot()))}"
            )
        config_json = rule_config_to_json(rule_config)
        await self.db.execute(
            "INSERT INTO hyper_permission_rules (permission_id, rule_type, rule_config, "
            "group_id, user_id, priority, is_deny) "
            "SELECT p.id, $2, $3, $4, $5, $6, $7 FROM hyper_permissions p "
            "WHERE p.codename = $1 AND p.model_name = $8",
            codename,
            rule_type,
            config_json,
            group_id,
            user_id,
            priority,
            is_deny,
            model_name,
        )
        await self._record(
            "add_rule",
            EntityRef("rule", (codename, model_name)),
            {
                "rule_type": rule_type,
                "is_deny": is_deny,
                "group_id": group_id,
                "user_id": user_id,
            },
        )

    async def has_perm_with_rules(
        self,
        user,
        perm: str,
        model_name: str,
        obj: PermissionObj | None = None,
        request: Request | None = None,
    ) -> bool:
        """Full permission check: model-level + object-level + conditional rules.

        This is the highest-level check combining all RBAC layers.
        """
        if not user.is_active:
            return False
        if _is_superuser(user):
            return True

        # Check model-level permission first
        has_model = await self.has_perm(user, perm, model_name)

        # Load applicable rules (cached per user+perm for request lifetime)
        rules = await self._load_rules(user, perm, model_name)

        if not rules:
            # No rules defined — fall back to model-level perm
            return has_model

        # Evaluate deny rules first (highest priority)
        deny_rules = [r for r in rules if r["is_deny"]]
        allow_rules = [r for r in rules if not r["is_deny"]]

        for rule in deny_rules:
            result = await self._evaluate_rule(user, obj, request, rule)
            # A deny rule that MATCHES denies. A deny rule that is INAPPLICABLE
            # (missing obj/request) also denies — fail closed. Otherwise a
            # non-firing deny in a deny-only ruleset would fall through to the
            # `return has_model` allow below, exactly the bypass this guards.
            if result is INAPPLICABLE or result:
                return False  # Explicit deny (or unevaluatable deny → fail closed)

        # If there are allow rules, at least one must DEFINITELY match.
        # INAPPLICABLE never grants (only a real match does).
        if allow_rules:
            for rule in allow_rules:
                if await self._evaluate_rule(user, obj, request, rule) is True:
                    return True
            return False  # Allow rules exist but none matched

        return has_model

    async def _load_rules(self, user, codename: str, model_name: str) -> list[dict]:
        """Load all rules applicable to this user for this permission.

        Cached on user._rules_cache[codename.model_name] for request lifetime.
        Uses cached role tree to avoid re-executing CTE.
        """
        # The scope is part of the key: rules reach a user through their role
        # tree, which is tenant-scoped (kind and id), so the same codename can
        # resolve to different rules in two organizations — or an organization
        # and a plain tenant sharing its id — within one request.
        cache_key = (codename, model_name, _active_scope())
        cached_rules = self._memo_get(_MEMO_RULES, user, cache_key)
        if cached_rules is not None:
            return cached_rules

        user_id = _user_pk(user)
        if user_id is None:
            return []

        # Use cached role tree instead of inline CTE
        role_tree = await self._get_role_tree(user)
        if role_tree:
            placeholders = ", ".join(f"${i + 4}" for i in range(len(role_tree)))
            rows = await self.db.query(
                "SELECT r.rule_type, r.rule_config, r.is_deny, r.priority "
                "FROM hyper_permission_rules r "
                "JOIN hyper_permissions p ON r.permission_id = p.id "
                "WHERE p.codename = $2 AND p.model_name = $3 "
                "AND ("
                f"  r.user_id = $1 OR r.group_id IN ({placeholders})"
                "  OR (r.user_id IS NULL AND r.group_id IS NULL)"
                ") "
                "ORDER BY r.is_deny DESC, r.priority ASC",
                user_id,
                codename,
                model_name,
                *role_tree,
            )
        else:
            rows = await self.db.query(
                "SELECT r.rule_type, r.rule_config, r.is_deny, r.priority "
                "FROM hyper_permission_rules r "
                "JOIN hyper_permissions p ON r.permission_id = p.id "
                "WHERE p.codename = $2 AND p.model_name = $3 "
                "AND (r.user_id = $1 OR (r.user_id IS NULL AND r.group_id IS NULL)) "
                "ORDER BY r.is_deny DESC, r.priority ASC",
                user_id,
                codename,
                model_name,
            )

        result = []
        cols = ["rule_type", "rule_config", "is_deny", "priority"]
        for row in rows:
            d = dict(zip(cols, row)) if not isinstance(row, dict) else row
            d["rule_config"] = rule_config_from_json(d["rule_type"], d["rule_config"])
            result.append(d)

        self._memo_set(_MEMO_RULES, user, cache_key, result)
        return result

    async def _evaluate_rule(
        self,
        user,
        obj: PermissionObj | None,
        request: Request | None,
        rule: dict[str, str | int | bool | RuleConfig],
    ) -> bool | object:
        """Evaluate a single rule against the current context.

        Returns True/False for a definite match/no-match, or the INAPPLICABLE
        sentinel when a built-in evaluator lacks the context (obj/request) to
        decide. Callers must treat INAPPLICABLE distinctly (fail closed for deny,
        never-grant for allow).
        """
        rule_type = rule["rule_type"]
        config = rule["rule_config"]

        # One lookup: the five built-ins are seeded entries like any other, so
        # there is no second place a rule type can come from and no order
        # between them to get wrong.
        evaluator = _RULE_EVALUATORS.get(rule_type)
        if evaluator is None:
            # A rule type nobody registered cannot be decided. Answering False
            # ("did not match") made a DENY rule of that type deny nothing;
            # INAPPLICABLE makes the deny hold and the allow grant nothing.
            return INAPPLICABLE
        # An evaluator that raises has not decided either: the same answer,
        # for the same reason. Letting the exception out would answer the
        # request with a 500 instead of the rule's verdict and would read,
        # at the next caller up that catches broadly, as "no rule applied".
        try:
            if inspect.iscoroutinefunction(evaluator):
                return await evaluator(user, obj, request, config)
            return evaluator(user, obj, request, config)
        # blind-except: fail closed where access is decided — an evaluator error is INAPPLICABLE, which keeps a deny rule denying and lets an allow rule grant nothing; the error is logged with its rule type.
        except Exception:
            logger.opt(exception=True).error(
                "permission rule evaluator for {rule_type!r} raised; the rule "
                "is treated as undecidable (deny holds, allow grants nothing)",
                rule_type=rule_type,
            )
            return INAPPLICABLE

    # ── Field-level permissions ───────────────────────────────────────────

    async def set_field_access(
        self,
        model_name: str,
        field_name: str,
        access: FieldAccess | str = FieldAccess.HIDDEN,
        group_id: int | None = None,
        user_id: int | None = None,
    ):
        """Set field access level for a group or user.

        access: a :class:`FieldAccess` member or its value; any other
        spelling is refused by name before anything is written.

        Sessions freeze field access at login. A group's rule reaches every
        holder of the group through the policy generation, raised in the same
        transaction as the rule; a user's rule reaches that user through their
        own epoch.
        """
        try:
            access = FieldAccess(access).value
        except ValueError:
            raise ValueError(
                f"field access {access!r} is not one of "
                f"{[member.value for member in FieldAccess]}"
            ) from None
        if group_id is not None:
            async with self.db.transaction():
                await self._begin_policy_change()
                await self.db.execute(
                    "INSERT INTO hyper_field_permissions (model_name, field_name, group_id, access) "
                    "VALUES ($1, $2, $3, $4) "
                    "ON CONFLICT (model_name, field_name, group_id) "
                    "WHERE group_id IS NOT NULL "
                    "DO UPDATE SET access = EXCLUDED.access",
                    model_name,
                    field_name,
                    group_id,
                    access,
                )
                await self._record(
                    "set_field_access",
                    EntityRef("field", (model_name, field_name)),
                    {"access": access, "group_id": group_id, "user_id": user_id},
                )
            return
        if user_id is not None:
            await self.db.execute(
                "INSERT INTO hyper_field_permissions (model_name, field_name, user_id, access) "
                "VALUES ($1, $2, $3, $4) "
                "ON CONFLICT (model_name, field_name, user_id) "
                "WHERE user_id IS NOT NULL "
                "DO UPDATE SET access = EXCLUDED.access",
                model_name,
                field_name,
                user_id,
                access,
            )
            await self._record(
                "set_field_access",
                EntityRef("field", (model_name, field_name)),
                {"access": access, "group_id": group_id, "user_id": user_id},
            )
            await self._after_authorization_change(user_id)

    async def get_field_access(self, user, model_name: str) -> dict[str, str]:
        """Get field access levels for a user on a model.

        Returns {field_name: "hidden"|"readonly"|"writable"} for restricted fields.
        Fields not in the result are writable (default permissive).
        When multiple access levels apply, the most permissive wins.
        Cached per request on user._field_access_{model}.
        """
        # Scoped like the role tree it is derived from, so a field map
        # resolved inside one organization is never served in another, nor in a
        # plain tenant sharing its id.
        scope = (model_name, _active_scope())
        cached = self._memo_get(_MEMO_FIELD_ACCESS, user, scope)
        if cached is not None:
            return cached

        if _is_superuser(user):
            self._memo_set(_MEMO_FIELD_ACCESS, user, scope, {})
            return {}

        user_id = _user_pk(user)
        if user_id is None:
            return {}

        role_tree = await self._get_role_tree(user)
        if role_tree:
            placeholders = ", ".join(f"${i + 3}" for i in range(len(role_tree)))
            rows = await self.db.query(
                "SELECT fp.field_name, fp.access FROM hyper_field_permissions fp "
                "WHERE fp.model_name = $2 "
                f"AND (fp.user_id = $1 OR fp.group_id IN ({placeholders}))",
                user_id,
                model_name,
                *role_tree,
            )
        else:
            rows = await self.db.query(
                "SELECT fp.field_name, fp.access FROM hyper_field_permissions fp "
                "WHERE fp.model_name = $2 AND fp.user_id = $1",
                user_id,
                model_name,
            )

        # Most permissive wins when multiple entries exist for same field
        access_map: dict[str, str] = {}
        for row in rows:
            field = row["field_name"] if isinstance(row, dict) else row[0]
            level = row["access"] if isinstance(row, dict) else row[1]
            existing = access_map.get(field)
            if existing is None or _ACCESS_RANK.get(level, 0) > _ACCESS_RANK.get(
                existing, 0
            ):
                access_map[field] = level

        self._memo_set(_MEMO_FIELD_ACCESS, user, scope, access_map)
        return access_map

    async def get_all_field_access(self, user_id: int) -> dict[str, dict[str, str]]:
        """Get all field access levels for a user across all models.

        Returns ``{model_name: {field_name: "hidden"|"readonly"|"writable"}}``
        for all restricted fields. Used by ``build_session_data()`` to cache
        field permissions in the session at login time.
        """
        role_tree = await self._get_role_tree_by_id(user_id)
        if role_tree:
            placeholders = ", ".join(f"${i + 2}" for i in range(len(role_tree)))
            rows = await self.db.query(
                "SELECT fp.model_name, fp.field_name, fp.access "
                "FROM hyper_field_permissions fp "
                f"WHERE fp.user_id = $1 OR fp.group_id IN ({placeholders})",
                user_id,
                *role_tree,
            )
        else:
            rows = await self.db.query(
                "SELECT fp.model_name, fp.field_name, fp.access "
                "FROM hyper_field_permissions fp WHERE fp.user_id = $1",
                user_id,
            )

        result: dict[str, dict[str, str]] = {}
        for row in rows:
            model = row["model_name"] if isinstance(row, dict) else row[0]
            field = row["field_name"] if isinstance(row, dict) else row[1]
            level = row["access"] if isinstance(row, dict) else row[2]
            model_map = result.setdefault(model, {})
            existing = model_map.get(field)
            if existing is None or _ACCESS_RANK.get(level, 0) > _ACCESS_RANK.get(
                existing, 0
            ):
                model_map[field] = level
        return result

    async def filter_fields(
        self, user, model_name: str, data: dict[str, object], mode: str = "read"
    ) -> dict[str, object]:
        """Filter a data dict based on field-level permissions.

        mode="read": remove hidden fields
        mode="write": remove hidden + readonly fields
        """
        access = await self.get_field_access(user, model_name)
        if not access:
            return data  # No restrictions

        result = {}
        for key, value in data.items():
            level = access.get(key, "writable")
            if mode == "read" and level == "hidden":
                continue
            if mode == "write" and level in _HIDDEN_LEVELS:
                continue
            result[key] = value
        return result

    # ── Explain / audit methods ─────────────────────────────────────────

    async def explain_effective_permissions(self, user_id: int) -> dict[str, object]:
        """Build a complete permission picture for a user.

        Returns all permissions with source attribution — where each perm
        came from (direct, group name, inherited via chain).
        Used by admin "Effective Permissions" view.
        """
        user_info = await self.get_user_by_id(user_id)
        if user_info is None:
            return {"user": None}

        # Every query below resolves the same scope the live checks do: under a
        # tenant context the user's global roles plus that tenant's roles, with
        # no context only the global ones — the tenant matched by kind AND id.
        # An explanation that showed a wider set than the check enforces would
        # be worse than no explanation.
        scope = _active_scope()
        if scope is not None:
            ug_scope = (
                "AND ((ug.tenant_kind = $2::text AND ug.tenant_id = $3::bigint) "
                "OR (ug.tenant_id IS NULL AND g.org_rank IS NULL))"
            )
            up_scope = (
                "AND (up.tenant_id IS NULL OR "
                "(up.tenant_kind = $2::text AND up.tenant_id = $3::bigint))"
            )
            role_tree = _SCOPED_ROLE_TREE
            perm_where = (
                "WHERE (gp.tenant_id IS NULL OR "
                "(gp.tenant_kind = $2::text AND gp.tenant_id = $3::bigint))"
            )
            args: tuple[int | str | None, ...] = (user_id, *tenant_key_params(scope))
        else:
            ug_scope = "AND ug.tenant_id IS NULL AND g.org_rank IS NULL"
            up_scope = "AND up.tenant_id IS NULL"
            role_tree = _GLOBAL_ROLE_TREE
            perm_where = "WHERE gp.tenant_id IS NULL"
            args = (user_id,)

        # Groups with names
        groups = await self.db.query(
            "SELECT g.id, g.name, g.parent_id, g.priority, "
            "g.tenant_kind::text AS tenant_kind, g.tenant_id "
            "FROM hyper_groups g "
            "JOIN hyper_user_groups ug ON g.id = ug.group_id "
            f"WHERE ug.user_id = $1 {ug_scope} ORDER BY g.priority ASC, g.id ASC",
            *args,
        )
        group_list = []
        for r in groups:
            g = (
                dict(
                    zip(
                        [
                            "id",
                            "name",
                            "parent_id",
                            "priority",
                            "tenant_kind",
                            "tenant_id",
                        ],
                        r,
                    )
                )
                if not isinstance(r, dict)
                else r
            )
            group_list.append(g)

        # Direct permissions with source
        direct_rows = await self.db.query(
            "SELECT p.codename, p.model_name, p.name "
            "FROM hyper_permissions p "
            "JOIN hyper_user_permissions up ON p.id = up.permission_id "
            f"WHERE up.user_id = $1 {up_scope}",
            *args,
        )
        direct_perms = []
        for r in direct_rows:
            d = (
                dict(zip(["codename", "model_name", "name"], r))
                if not isinstance(r, dict)
                else r
            )
            d["source"] = "direct"
            d["via"] = ""
            direct_perms.append(d)

        # Group permissions with source (including hierarchy)
        group_rows = await self.db.query(
            "WITH RECURSIVE role_tree(id, group_name, path, depth) AS ("
            "  SELECT ug.group_id, g.name, CAST(g.name AS TEXT), 0 "
            "  FROM hyper_user_groups ug "
            "  JOIN hyper_groups g ON g.id = ug.group_id "
            f"  WHERE ug.user_id = $1 {ug_scope} "
            "  UNION ALL "
            "  SELECT g.parent_id, g2.name, rt.path || ' → ' || g2.name, rt.depth + 1 "
            "  FROM hyper_groups g "
            "  JOIN role_tree rt ON g.id = rt.id "
            "  JOIN hyper_groups g2 ON g2.id = g.parent_id "
            # The same step rule and bounds as _ROLE_TREE_STEP / _role_tree: an
            # explanation never shows a permission the live check would not
            # grant, and ends over any data the live check ends over.
            "  WHERE (g.org_rank IS NOT NULL OR g2.org_rank IS NULL) "
            f"  AND rt.depth < {HIERARCHY_MAX_DEPTH - 1}"
            ") CYCLE id SET is_cycle USING cycle_path "
            "SELECT DISTINCT p.codename, p.model_name, p.name, rt.group_name, rt.path "
            "FROM hyper_permissions p "
            "JOIN hyper_group_permissions gp ON p.id = gp.permission_id "
            "JOIN role_tree rt ON gp.group_id = rt.id AND NOT rt.is_cycle "
            f"{perm_where}",
            *args,
        )
        inherited_perms = []
        for r in group_rows:
            d = (
                dict(zip(["codename", "model_name", "name", "group_name", "path"], r))
                if not isinstance(r, dict)
                else r
            )
            d["source"] = f"group:{d['group_name']}"
            d["via"] = d.get("path", "")
            inherited_perms.append(d)

        # Object permissions
        obj_rows = await self.db.query(
            f"{role_tree}"
            "SELECT p.codename, p.model_name, op.object_id, "
            "CASE WHEN op.user_id IS NOT NULL THEN 'direct' ELSE 'group' END AS source "
            "FROM hyper_object_permissions op "
            "JOIN hyper_permissions p ON op.permission_id = p.id "
            "WHERE op.user_id = $1 OR op.group_id IN (SELECT id FROM role_tree)",
            *args,
        )
        object_perms = []
        for r in obj_rows:
            d = (
                dict(zip(["codename", "model_name", "object_id", "source"], r))
                if not isinstance(r, dict)
                else r
            )
            object_perms.append(d)

        # Rules (with hierarchy)
        rule_rows = await self.db.query(
            f"{role_tree}"
            "SELECT p.codename, p.model_name, r.rule_type, r.rule_config, r.is_deny, r.priority, "
            "CASE WHEN r.user_id IS NOT NULL THEN 'direct' "
            "WHEN r.group_id IS NOT NULL THEN 'group' ELSE 'global' END AS scope "
            "FROM hyper_permission_rules r "
            "JOIN hyper_permissions p ON r.permission_id = p.id "
            "WHERE r.user_id = $1 OR r.group_id IN (SELECT id FROM role_tree) "
            "OR (r.user_id IS NULL AND r.group_id IS NULL) "
            "ORDER BY r.is_deny DESC, r.priority ASC",
            *args,
        )
        rules = []
        for r in rule_rows:
            d = (
                dict(
                    zip(
                        [
                            "codename",
                            "model_name",
                            "rule_type",
                            "rule_config",
                            "is_deny",
                            "priority",
                            "scope",
                        ],
                        r,
                    )
                )
                if not isinstance(r, dict)
                else r
            )
            d["rule_config"] = rule_config_to_dict(
                rule_config_from_json(d["rule_type"], d["rule_config"])
            )
            rules.append(d)

        # Field access (with hierarchy)
        field_rows = await self.db.query(
            f"{role_tree}"
            "SELECT fp.model_name, fp.field_name, fp.access, "
            "CASE WHEN fp.user_id IS NOT NULL THEN 'direct' ELSE 'group' END AS source "
            "FROM hyper_field_permissions fp "
            "WHERE fp.user_id = $1 OR fp.group_id IN (SELECT id FROM role_tree)",
            *args,
        )
        field_access = []
        for r in field_rows:
            d = (
                dict(zip(["model_name", "field_name", "access", "source"], r))
                if not isinstance(r, dict)
                else r
            )
            field_access.append(d)

        return {
            "user": user_info,
            "groups": group_list,
            "direct_permissions": direct_perms,
            "inherited_permissions": inherited_perms,
            "object_permissions": object_perms,
            "rules": rules,
            "field_access": field_access,
        }

    async def explain_permission_decision(
        self,
        user,
        perm: str,
        model_name: str,
        object_id: str | None = None,
        obj: PermissionObj | None = None,
        request: Request | None = None,
    ) -> dict[str, bool | list[dict[str, str | bool]]]:
        """Explain the full decision chain for a permission check.

        Returns {"allowed": bool, "steps": [{"check": str, "result": bool, "detail": str}]}
        Mirrors the has_perm_with_rules logic but records each decision point.
        """
        steps = []

        # Step 1: is_active
        is_active = user.is_active
        steps.append(
            {
                "check": "is_active",
                "result": is_active,
                "detail": "User is active" if is_active else "User is inactive",
            }
        )
        if not is_active:
            return {"allowed": False, "steps": steps}

        # Step 2: superuser
        is_su = _is_superuser(user)
        steps.append(
            {
                "check": "is_superuser",
                "result": is_su,
                "detail": "Superuser bypass" if is_su else "Not superuser",
            }
        )
        if is_su:
            return {"allowed": True, "steps": steps}

        # Step 3: model-level perm
        has_model = await self.has_perm(user, perm, model_name)
        perms = self.cached_permissions(user) or set()
        source = (
            f"{model_name}.{perm} in cache" if has_model else "not in user permissions"
        )
        steps.append({"check": "model_perm", "result": has_model, "detail": source})

        # Step 4: rules
        rules = await self._load_rules(user, perm, model_name)
        if not rules:
            steps.append(
                {
                    "check": "rules",
                    "result": True,
                    "detail": "No conditional rules defined",
                }
            )
            return {"allowed": has_model, "steps": steps}

        # Deny rules — mirror has_perm_with_rules: an inapplicable deny fails
        # closed (denies) rather than falling through to allow.
        deny_rules = [r for r in rules if r["is_deny"]]
        for rule in deny_rules:
            raw = await self._evaluate_rule(user, obj, request, rule)
            inapplicable = raw is INAPPLICABLE
            denied = inapplicable or bool(raw)
            if inapplicable:
                detail = f"Deny rule '{rule['rule_type']}' INAPPLICABLE (no context) — fail closed, access denied"
            elif denied:
                detail = f"Deny rule '{rule['rule_type']}' MATCHED — access denied"
            else:
                detail = f"Deny rule '{rule['rule_type']}' did not match"
            steps.append(
                {
                    "check": f"deny_rule:{rule['rule_type']}",
                    "result": denied,
                    "detail": detail,
                }
            )
            if denied:
                return {"allowed": False, "steps": steps}

        # Allow rules — only a definite match grants; INAPPLICABLE never does.
        allow_rules = [r for r in rules if not r["is_deny"]]
        if allow_rules:
            any_matched = False
            for rule in allow_rules:
                matched = await self._evaluate_rule(user, obj, request, rule) is True
                steps.append(
                    {
                        "check": f"allow_rule:{rule['rule_type']}",
                        "result": matched,
                        "detail": f"Allow rule '{rule['rule_type']}' {'MATCHED' if matched else 'did not match'}",
                    }
                )
                if matched:
                    any_matched = True
            if not any_matched:
                steps.append(
                    {
                        "check": "allow_rules_final",
                        "result": False,
                        "detail": "No allow rules matched",
                    }
                )
                return {"allowed": False, "steps": steps}
            return {"allowed": True, "steps": steps}

        return {"allowed": has_model, "steps": steps}

    # ── Policy import/export ──────────────────────────────────────────────

    async def export_policy(self) -> PolicyDocument:
        """Export the complete RBAC policy as a JSON-serializable document.

        Every reference is by NATURAL key, never by this database's row id: a
        group is ``{"name", "tenant_kind", "tenant_id"}``, a permission ``{"codename",
        "model_name"}``, a user their ``username``. Ids differ between two
        databases — a backup restored elsewhere, a staging policy copied to
        production — and a grant written as ``permission_id: 7`` binds to
        whatever is row 7 THERE. Every column the policy holds travels, the
        scope (``tenant_kind`` and ``tenant_id`` — an id alone names no tenant)
        of every group, grant and membership included, and each
        group's ``rate_limit_tier``, so :meth:`import_policy` of this document
        into an empty database gives back an export equal to this one.

        Useful for backup, staging→production migration, disaster recovery.
        """
        group_rows = await self.db.query(
            "SELECT g.id, g.name, g.tenant_kind::text AS tenant_kind, g.tenant_id, "
            "g.priority, g.rate_limit_tier, g.org_rank, p.name AS parent_name, "
            "p.tenant_kind::text AS parent_tenant_kind, "
            "p.tenant_id AS parent_tenant_id "
            "FROM hyper_groups g LEFT JOIN hyper_groups p ON p.id = g.parent_id "
            "ORDER BY g.id"
        )
        group_refs: dict[int, PolicyRef] = {
            row["id"]: {
                "name": row["name"],
                "tenant_kind": row["tenant_kind"],
                "tenant_id": row["tenant_id"],
            }
            for row in group_rows
        }
        perm_rows = await self.db.query(
            "SELECT id, codename, name, model_name FROM hyper_permissions ORDER BY id"
        )
        perm_refs: dict[int, PolicyRef] = {
            row["id"]: {"codename": row["codename"], "model_name": row["model_name"]}
            for row in perm_rows
        }

        def group_ref(group_id: int | None) -> PolicyRef | None:
            return None if group_id is None else group_refs[group_id]

        groups: list[PolicyRow] = [
            {
                "name": row["name"],
                "tenant_kind": row["tenant_kind"],
                "tenant_id": row["tenant_id"],
                "parent": None
                if row["parent_name"] is None
                else {
                    "name": row["parent_name"],
                    "tenant_kind": row["parent_tenant_kind"],
                    "tenant_id": row["parent_tenant_id"],
                },
                "priority": row["priority"],
                "rate_limit_tier": row["rate_limit_tier"],
                # org_rank travels with the group: it is what makes a group an
                # organization role, and an import that dropped it would turn
                # every organization template back into a platform group.
                "org_rank": row["org_rank"],
            }
            for row in group_rows
        ]
        permissions: list[PolicyRow] = [
            {
                "codename": row["codename"],
                "name": row["name"],
                "model_name": row["model_name"],
            }
            for row in perm_rows
        ]
        user_groups: list[PolicyRow] = [
            {
                "username": row["username"],
                "group": group_refs[row["group_id"]],
                "tenant_kind": row["tenant_kind"],
                "tenant_id": row["tenant_id"],
            }
            for row in await self.db.query(
                "SELECT u.username, ug.group_id, ug.tenant_kind::text AS tenant_kind, "
                "ug.tenant_id "
                "FROM hyper_user_groups ug JOIN hyper_users u ON u.id = ug.user_id "
                "ORDER BY ug.id"
            )
        ]
        group_permissions: list[PolicyRow] = [
            {
                "group": group_refs[row["group_id"]],
                "permission": perm_refs[row["permission_id"]],
                "tenant_kind": row["tenant_kind"],
                "tenant_id": row["tenant_id"],
            }
            for row in await self.db.query(
                "SELECT group_id, permission_id, tenant_kind::text AS tenant_kind, "
                "tenant_id "
                "FROM hyper_group_permissions ORDER BY id"
            )
        ]
        user_permissions: list[PolicyRow] = [
            {
                "username": row["username"],
                "permission": perm_refs[row["permission_id"]],
                "tenant_kind": row["tenant_kind"],
                "tenant_id": row["tenant_id"],
            }
            for row in await self.db.query(
                "SELECT u.username, up.permission_id, "
                "up.tenant_kind::text AS tenant_kind, up.tenant_id "
                "FROM hyper_user_permissions up JOIN hyper_users u ON u.id = up.user_id "
                "ORDER BY up.id"
            )
        ]
        object_permissions: list[PolicyRow] = [
            {
                "username": row["username"],
                "group": group_ref(row["group_id"]),
                "permission": perm_refs[row["permission_id"]],
                "object_model": row["object_model"],
                "object_id": row["object_id"],
            }
            for row in await self.db.query(
                "SELECT u.username, op.group_id, op.permission_id, op.object_model, "
                "op.object_id FROM hyper_object_permissions op "
                "LEFT JOIN hyper_users u ON u.id = op.user_id ORDER BY op.id"
            )
        ]
        permission_rules: list[PolicyRow] = [
            {
                "permission": perm_refs[row["permission_id"]],
                "rule_type": row["rule_type"],
                # Deserialized through the typed system, so the document holds
                # the rule's config as data rather than as stored text.
                "rule_config": rule_config_to_dict(
                    rule_config_from_json(row["rule_type"], row["rule_config"])
                ),
                "group": group_ref(row["group_id"]),
                "username": row["username"],
                "priority": row["priority"],
                "is_deny": row["is_deny"],
            }
            for row in await self.db.query(
                "SELECT pr.permission_id, pr.rule_type, pr.rule_config, pr.group_id, "
                "u.username, pr.priority, pr.is_deny FROM hyper_permission_rules pr "
                "LEFT JOIN hyper_users u ON u.id = pr.user_id ORDER BY pr.id"
            )
        ]
        field_permissions: list[PolicyRow] = [
            {
                "model_name": row["model_name"],
                "field_name": row["field_name"],
                "group": group_ref(row["group_id"]),
                "username": row["username"],
                "access": row["access"],
            }
            for row in await self.db.query(
                "SELECT fp.model_name, fp.field_name, fp.group_id, u.username, "
                "fp.access FROM hyper_field_permissions fp "
                "LEFT JOIN hyper_users u ON u.id = fp.user_id ORDER BY fp.id"
            )
        ]
        return {
            "version": POLICY_VERSION,
            "exported_at": _utc_now().isoformat(),
            "groups": groups,
            "permissions": permissions,
            "user_groups": user_groups,
            "group_permissions": group_permissions,
            "user_permissions": user_permissions,
            "object_permissions": object_permissions,
            "permission_rules": permission_rules,
            "field_permissions": field_permissions,
        }

    async def import_policy(
        self, data: dict[str, object], *, clear_existing: bool = False
    ) -> dict[str, dict[str, int] | list[str]]:
        """Import an RBAC policy document (as produced by :meth:`export_policy`).

        All or nothing. The WHOLE document is validated before anything is
        written — every row's shape, every rule type and config, every access
        level, every group, permission and username it references (in the
        document or already in the database), and that the resulting group
        hierarchy has no cycle — and every refusal is reported by name. Only a
        document with none is written, in ONE transaction that raises the
        policy generation first, so no reader ever sees the policy half
        replaced (``clear_existing`` empties the eight RBAC tables inside that
        same transaction), a database error rolls every row back, and every
        live session re-materializes on its next request.

        By default merges: groups and permissions are matched by natural key
        and updated in place, grants and memberships are added when absent,
        field-access rules take the document's level. ``clear_existing=True``
        replaces the policy outright.

        Returns ``{"imported": {section: count}, "errors": [str]}``; when
        ``errors`` is non-empty nothing was written and ``imported`` is empty.
        """
        errors = _validate_policy_document(data)
        if errors:
            return {"imported": {}, "errors": errors}
        sections = {name: data.get(name, []) for name in _POLICY_SECTIONS}
        refused: list[str] = []
        try:
            async with self.db.transaction():
                await self._begin_policy_change()
                if clear_existing:
                    for table in _POLICY_TABLES_CHILDREN_FIRST:
                        await self.db.execute(f"DELETE FROM {table}")
                refused = await self._resolve_policy_references(sections)
                if refused:
                    raise _PolicyRefused
                imported = await self._write_policy(sections)
                await self._record(
                    "import_policy",
                    # The site-wide RBAC policy: the one an import replaces or merges into.
                    EntityRef("policy", "site"),
                    {
                        "imported": imported,
                        "clear_existing": clear_existing,
                        "error_count": 0,
                    },
                )
        except _PolicyRefused:
            return {"imported": {}, "errors": refused}
        except DatabaseError as exc:
            return {
                "imported": {},
                "errors": [f"policy import refused, nothing written: {exc}"],
            }
        return {"imported": imported, "errors": []}

    async def _resolve_policy_references(
        self, sections: dict[str, list[PolicyRow]]
    ) -> list[str]:
        """Every reference in a validated document that the database cannot
        satisfy, by name — and a hierarchy that would close a cycle.

        Runs inside the import's transaction, after any clear, so it judges the
        policy the import will actually write into.
        """
        existing_groups = await self.db.query(
            "SELECT g.name, g.tenant_kind::text AS tenant_kind, g.tenant_id, "
            "p.name AS parent_name, p.tenant_kind::text AS parent_tenant_kind, "
            "p.tenant_id AS parent_tenant_id "
            "FROM hyper_groups g LEFT JOIN hyper_groups p ON p.id = g.parent_id"
        )
        parents: dict[
            tuple[str, str | None, int | None],
            tuple[str, str | None, int | None] | None,
        ] = {
            (row["name"], row["tenant_kind"], row["tenant_id"]): None
            if row["parent_name"] is None
            else (
                row["parent_name"],
                row["parent_tenant_kind"],
                row["parent_tenant_id"],
            )
            for row in existing_groups
        }
        for group in sections["groups"]:
            parent = group.get("parent")
            parents[_group_key(group)] = None if parent is None else _group_key(parent)
        known_perms = {
            (row["codename"], row["model_name"])
            for row in await self.db.query(
                "SELECT codename, model_name FROM hyper_permissions"
            )
        }
        known_perms.update(
            (perm["codename"], perm["model_name"]) for perm in sections["permissions"]
        )
        usernames = sorted(
            {
                row["username"]
                for name in _POLICY_SECTIONS
                for row in sections[name]
                if row.get("username") is not None
            }
        )
        found_users = {
            row["username"]
            for row in await self.db.query(
                "SELECT username FROM hyper_users WHERE username = ANY($1::text[])",
                usernames,
            )
        }
        refused: list[str] = [
            f"user {name!r} does not exist in this database"
            for name in usernames
            if name not in found_users
        ]
        for name in _POLICY_SECTIONS:
            for index, row in enumerate(sections[name]):
                for key in ("group", "parent"):
                    ref = row.get(key)
                    if ref is not None and _group_key(ref) not in parents:
                        refused.append(
                            f"{name}[{index}].{key}: group {_group_key(ref)!r} "
                            "is neither in the document nor in this database"
                        )
                perm = row.get("permission")
                if perm is not None and (
                    (perm["codename"], perm["model_name"]) not in known_perms
                ):
                    refused.append(
                        f"{name}[{index}].permission: "
                        f"{perm['model_name']}.{perm['codename']} is neither in "
                        "the document nor in this database"
                    )
        for start in parents:
            seen = {start}
            step = parents[start]
            while step is not None and step in parents:
                if step in seen:
                    refused.append(
                        f"groups: the hierarchy through {start!r} closes a cycle"
                    )
                    break
                seen.add(step)
                step = parents[step]
        return refused

    async def _write_policy(
        self, sections: dict[str, list[PolicyRow]]
    ) -> dict[str, int]:
        """Write a validated, resolved document. Inside the import transaction."""
        imported: dict[str, int] = {}
        for group in sections["groups"]:
            conflict = (
                "ON CONFLICT (name) WHERE tenant_id IS NULL"
                if group["tenant_id"] is None
                else "ON CONFLICT (name, tenant_kind, tenant_id)"
            )
            await self.db.execute(
                "INSERT INTO hyper_groups "
                "(name, tenant_kind, tenant_id, priority, rate_limit_tier, org_rank) "
                f"VALUES ($1, $2, $3, $4, $5, $6) {conflict} DO UPDATE SET "
                "priority = EXCLUDED.priority, "
                "rate_limit_tier = EXCLUDED.rate_limit_tier, "
                "org_rank = EXCLUDED.org_rank, updated_at = NOW()",
                group["name"],
                group["tenant_kind"],
                group["tenant_id"],
                group["priority"],
                group["rate_limit_tier"],
                group["org_rank"],
            )
        imported["groups"] = len(sections["groups"])
        group_ids = {
            (row["name"], row["tenant_kind"], row["tenant_id"]): row["id"]
            for row in await self.db.query(
                "SELECT id, name, tenant_kind::text AS tenant_kind, tenant_id "
                "FROM hyper_groups"
            )
        }
        # Every imported group's parent is cleared first, then the document's
        # edges are written. The document's hierarchy was checked acyclic
        # (``_resolve_policy_references``), but the table's guard checks each
        # UPDATE against the edges as they stand at that moment: re-parenting
        # in document order could meet an OLD edge the document is about to
        # remove and be refused as a cycle midway. With the imported groups'
        # edges cleared, each write adds an edge of the final, acyclic graph.
        await self.db.execute(
            "UPDATE hyper_groups SET parent_id = NULL "
            "WHERE id = ANY($1::bigint[]) AND parent_id IS NOT NULL",
            [group_ids[_group_key(group)] for group in sections["groups"]],
        )
        for group in sections["groups"]:
            parent = group["parent"]
            if parent is None:
                continue
            await self.db.execute(
                "UPDATE hyper_groups SET parent_id = $1 WHERE id = $2",
                group_ids[_group_key(parent)],
                group_ids[_group_key(group)],
            )

        for perm in sections["permissions"]:
            await self.db.execute(
                "INSERT INTO hyper_permissions (codename, name, model_name) "
                "VALUES ($1, $2, $3) ON CONFLICT (codename, model_name) "
                "DO UPDATE SET name = EXCLUDED.name",
                perm["codename"],
                perm["name"],
                perm["model_name"],
            )
        imported["permissions"] = len(sections["permissions"])
        perm_ids = {
            (row["codename"], row["model_name"]): row["id"]
            for row in await self.db.query(
                "SELECT id, codename, model_name FROM hyper_permissions"
            )
        }
        usernames = sorted(
            {
                row["username"]
                for name in _POLICY_SECTIONS
                for row in sections[name]
                if row.get("username") is not None
            }
        )
        user_ids = {
            row["username"]: row["id"]
            for row in await self.db.query(
                "SELECT id, username FROM hyper_users WHERE username = ANY($1::text[])",
                usernames,
            )
        }

        def gid(row: PolicyRow) -> int | None:
            ref = row.get("group")
            return None if ref is None else group_ids[_group_key(ref)]

        def uid(row: PolicyRow) -> int | None:
            name = row.get("username")
            return None if name is None else user_ids[name]

        def pid(row: PolicyRow) -> int:
            perm = row["permission"]
            return perm_ids[(perm["codename"], perm["model_name"])]

        for row in sections["user_groups"]:
            await self.db.execute(
                "INSERT INTO hyper_user_groups "
                "(user_id, group_id, tenant_kind, tenant_id) "
                "VALUES ($1, $2, $3, $4) ON CONFLICT DO NOTHING",
                uid(row),
                gid(row),
                row["tenant_kind"],
                row["tenant_id"],
            )
        imported["user_groups"] = len(sections["user_groups"])
        for row in sections["group_permissions"]:
            await self.db.execute(
                "INSERT INTO hyper_group_permissions "
                "(group_id, permission_id, tenant_kind, tenant_id) "
                "VALUES ($1, $2, $3, $4) ON CONFLICT DO NOTHING",
                gid(row),
                pid(row),
                row["tenant_kind"],
                row["tenant_id"],
            )
        imported["group_permissions"] = len(sections["group_permissions"])
        for row in sections["user_permissions"]:
            await self.db.execute(
                "INSERT INTO hyper_user_permissions "
                "(user_id, permission_id, tenant_kind, tenant_id) "
                "VALUES ($1, $2, $3, $4) ON CONFLICT DO NOTHING",
                uid(row),
                pid(row),
                row["tenant_kind"],
                row["tenant_id"],
            )
        imported["user_permissions"] = len(sections["user_permissions"])
        for row in sections["object_permissions"]:
            await self.db.execute(
                "INSERT INTO hyper_object_permissions "
                "(user_id, group_id, permission_id, object_model, object_id) "
                "VALUES ($1, $2, $3, $4, $5) ON CONFLICT DO NOTHING",
                uid(row),
                gid(row),
                pid(row),
                row["object_model"],
                row["object_id"],
            )
        imported["object_permissions"] = len(sections["object_permissions"])
        for row in sections["permission_rules"]:
            # A rule has no natural key, so an identical rule already present
            # is kept rather than doubled: merging a document twice leaves one.
            await self.db.execute(
                "INSERT INTO hyper_permission_rules "
                "(permission_id, rule_type, rule_config, group_id, user_id, "
                "priority, is_deny) "
                "SELECT $1, $2, $3, $4, $5, $6, $7 WHERE NOT EXISTS ("
                "SELECT 1 FROM hyper_permission_rules WHERE permission_id = $1 "
                "AND rule_type = $2 AND rule_config = $3 "
                "AND group_id IS NOT DISTINCT FROM $4 "
                "AND user_id IS NOT DISTINCT FROM $5 "
                "AND priority = $6 AND is_deny = $7)",
                pid(row),
                row["rule_type"],
                rule_config_to_json(
                    rule_config_from_json(row["rule_type"], row["rule_config"])
                ),
                gid(row),
                uid(row),
                row["priority"],
                row["is_deny"],
            )
        imported["permission_rules"] = len(sections["permission_rules"])
        for row in sections["field_permissions"]:
            holder = gid(row)
            if holder is not None:
                await self.db.execute(
                    "INSERT INTO hyper_field_permissions "
                    "(model_name, field_name, group_id, access) "
                    "VALUES ($1, $2, $3, $4) "
                    "ON CONFLICT (model_name, field_name, group_id) "
                    "WHERE group_id IS NOT NULL "
                    "DO UPDATE SET access = EXCLUDED.access",
                    row["model_name"],
                    row["field_name"],
                    holder,
                    row["access"],
                )
            else:
                await self.db.execute(
                    "INSERT INTO hyper_field_permissions "
                    "(model_name, field_name, user_id, access) "
                    "VALUES ($1, $2, $3, $4) "
                    "ON CONFLICT (model_name, field_name, user_id) "
                    "WHERE user_id IS NOT NULL "
                    "DO UPDATE SET access = EXCLUDED.access",
                    row["model_name"],
                    row["field_name"],
                    uid(row),
                    row["access"],
                )
        imported["field_permissions"] = len(sections["field_permissions"])
        return imported

    # ── Tenant-scoped permissions ─────────────────────────────────────────

    async def grant_tenant_perm(
        self,
        user_id: int,
        codename: str,
        model_name: str,
        tenant: TenantKey,
    ) -> None:
        """Grant a permission to a user within a specific tenant (kind and id).

        Uses INSERT...SELECT pattern matching grant_user_perm.
        """
        if not isinstance(tenant, TenantKey):
            raise TypeError(f"tenant must be a TenantKey, got {tenant!r}")
        kind, tenant_id = tenant_key_params(tenant)
        await self.db.execute(
            "INSERT INTO hyper_user_permissions "
            "(user_id, permission_id, tenant_kind, tenant_id) "
            "SELECT $1, p.id, $3::text, $4::bigint FROM hyper_permissions p "
            "WHERE p.codename = $2 AND p.model_name = $5 "
            "ON CONFLICT DO NOTHING",
            user_id,
            codename,
            kind,
            tenant_id,
            model_name,
        )
        await self._record(
            "grant_tenant_perm",
            EntityRef("user", user_id),
            {"codename": codename, "model": model_name, **_scope_detail(tenant)},
            tenant=tenant,
        )
        await self._after_authorization_change(user_id)

    async def revoke_tenant_perm(
        self,
        user_id: int,
        codename: str,
        model_name: str,
        tenant: TenantKey,
    ) -> None:
        """Revoke a permission granted to a user inside one tenant (kind and id);
        the same id's grant in another kind of tenant is left alone."""
        if not isinstance(tenant, TenantKey):
            raise TypeError(f"tenant must be a TenantKey, got {tenant!r}")
        kind, tenant_id = tenant_key_params(tenant)
        await self.db.execute(
            "DELETE FROM hyper_user_permissions "
            "WHERE user_id = $1 AND tenant_kind = $2::text AND tenant_id = $3::bigint "
            "AND permission_id = (SELECT id FROM hyper_permissions "
            "WHERE codename = $4 AND model_name = $5)",
            user_id,
            kind,
            tenant_id,
            codename,
            model_name,
        )
        await self._record(
            "revoke_tenant_perm",
            EntityRef("user", user_id),
            {"codename": codename, "model": model_name, **_scope_detail(tenant)},
            tenant=tenant,
        )
        await self._after_authorization_change(user_id)

    async def has_tenant_perm(
        self,
        user,
        perm: str,
        model_name: str | None = None,
        tenant: TenantKey | None = None,
    ) -> bool:
        """Check if a user has a permission within a specific tenant.

        ``tenant`` (kind and id) is activated for the check; None uses the
        current tenant context. Returns True if the user has the permission
        globally OR in that tenant — never because of a grant made in another
        kind of tenant sharing the id.
        """
        if not user.is_active:
            return False
        if _is_superuser(user):
            return True

        if tenant is not None:
            # Explicit tenant — activate it, kind and all, for this check.
            with tenant_context(tenant.tenant_id, kind=tenant.kind):
                return await self.has_perm(user, perm, model_name)

        # No explicit tenant — use current context (or global)
        return await self.has_perm(user, perm, model_name)


# ── Built-in rule evaluators ─────────────────────────────────────────────────
#
# Evaluators are TRISTATE: they return True (rule matches), False (rule
# definitely does not match), or INAPPLICABLE (the rule cannot be evaluated
# because required context — obj or request — is missing). Conflating
# "inapplicable" with False is a security bug for DENY rules: a deny rule that
# merely cannot fire would fall through to allow. has_perm_with_rules treats an
# inapplicable DENY as fail-closed (deny); an inapplicable ALLOW never grants.
INAPPLICABLE = immortal(object())


def _eval_is_owner(user, obj: PermissionObj | None, config: IsOwnerConfig):
    """Check if the user owns the object (obj.owner_field == user.id).

    Returns INAPPLICABLE when there is no object to test ownership against.
    """
    if obj is None:
        return INAPPLICABLE
    owner_field = config.owner_field
    # dynamic-attr: owner_field is a rule-config-driven field name read off an arbitrary permission-checked Model (dict objects fall through below)
    obj_owner = getattr(obj, owner_field, None)
    if obj_owner is None and isinstance(obj, dict):
        obj_owner = obj.get(owner_field)
    user_id = _user_pk(user)
    return obj_owner is not None and obj_owner == user_id


def _eval_time_window(config: TimeWindowConfig) -> bool:
    """Check if current time is within the allowed window."""
    try:
        tz = zone_info(config.timezone)
    except ValueError:
        tz = zone_info("UTC")
    # The wall clock the platform clock reads in the rule's zone, through the
    # one reading that names its instant: ``datetime.now(tz)`` reads through
    # zoneinfo's fromutc, which puts Casablanca's Dec 31 22:00-24:00Z at
    # Jan 1 from 2087 on (see ``civil.local_reading``).
    now = local_reading(_utc_now(), tz)
    h, m = map(int, config.start.split(":"))
    start_minutes = h * 60 + m
    h, m = map(int, config.end.split(":"))
    end_minutes = h * 60 + m
    current_minutes = now.hour * 60 + now.minute
    if start_minutes <= end_minutes:
        return start_minutes <= current_minutes <= end_minutes
    # Wraps midnight (e.g., 22:00 → 06:00)
    return current_minutes >= start_minutes or current_minutes <= end_minutes


def _eval_ip_range(request: Request | None, config: IpRangeConfig):
    """Check if request IP is in allowed CIDR ranges.

    Returns INAPPLICABLE when there is no request (or no client IP) to test —
    "cannot evaluate", distinct from "IP not in range".
    """
    if request is None:
        return INAPPLICABLE
    client_ip = request.client_ip
    if not client_ip:
        return INAPPLICABLE
    # An address or a configured range that does not parse cannot be decided.
    # It used to read as "not in range", so a DENY rule carrying one malformed
    # CIDR stopped denying anybody; INAPPLICABLE keeps the deny and grants
    # nothing through an allow.
    try:
        addr = ipaddress.ip_address(client_ip)
        networks = [ipaddress.ip_network(r, strict=False) for r in config.ranges]
    except ValueError:
        return INAPPLICABLE
    return any(addr in network for network in networks)


def _eval_field_match(obj: PermissionObj | None, config: FieldMatchConfig):
    """Check if object field matches allowed values.

    Returns INAPPLICABLE when there is no object to read the field from.
    """
    if obj is None:
        return INAPPLICABLE
    # dynamic-attr: field_name is a rule-config-driven attribute name read off an arbitrary permission-checked Model (dict objects fall through below)
    val = getattr(obj, config.field_name, None)
    if val is None and isinstance(obj, dict):
        val = obj.get(config.field_name)
    return val in config.values


async def _eval_custom(
    user, obj: PermissionObj | None, request: Request | None, config: CustomRuleConfig
) -> bool | object:
    """Call the registered evaluator a custom rule names. Sync or async.

    The ``module``/``function`` pair is a key into the evaluators the
    application registered with :func:`register_custom_rule` — never an import
    path: a rules row cannot make the process import anything. A rule naming no
    registered evaluator is INAPPLICABLE: a DENY rule it carries keeps denying,
    and it grants nothing. An evaluator that raises is INAPPLICABLE for the
    same reason (see ``_evaluate_rule``).
    """
    if not config.module or not config.function:
        return INAPPLICABLE
    func = _CUSTOM_RULE_EVALUATORS.get(_custom_rule_key(config.module, config.function))
    if func is None:
        return INAPPLICABLE
    if inspect.iscoroutinefunction(func):
        return await func(user, obj, request, config)
    return func(user, obj, request, config)


# ── The built-in rule types, as registry entries ─────────────────────────────
#
# Seeded here rather than at the registry's definition because the evaluators
# are defined above and the adapters below need them. Each adapter exists only
# to give the five built-ins the uniform ``(user, obj, request, config)``
# signature a registered evaluator has, so the registry holds one shape and
# ``_evaluate_rule`` is a single lookup. The underlying ``_eval_*`` functions
# keep their narrower signatures, which say exactly what each one can see.


def _builtin_is_owner(user, obj, request, config):
    """The ``is_owner`` rule type. ``request`` is not part of ownership."""
    return _eval_is_owner(user, obj, config)


def _builtin_time_window(user, obj, request, config):
    """The ``time_window`` rule type — decided entirely by the clock."""
    return _eval_time_window(config)


def _builtin_ip_range(user, obj, request, config):
    """The ``ip_range`` rule type — decided by the request's client address."""
    return _eval_ip_range(request, config)


def _builtin_field_match(user, obj, request, config):
    """The ``field_match`` rule type — decided by a field on the object."""
    return _eval_field_match(obj, config)


async def _builtin_custom(user, obj, request, config):
    """The ``custom`` rule type — dispatch to a configured module function."""
    return await _eval_custom(user, obj, request, config)


_RULE_EVALUATORS.seed(
    {
        "is_owner": _builtin_is_owner,
        "time_window": _builtin_time_window,
        "ip_range": _builtin_ip_range,
        "field_match": _builtin_field_match,
        "custom": _builtin_custom,
    }
)
