"""
Standalone HyperAdmin — auto-generated CRUD admin for HyperApp models.

No Django dependency. Introspects Model field annotations and auto-generates
list/add/edit/delete routes + HTML forms with the Zig template engine.

Usage:
    from hyperdjango import HyperApp, Model, Field
    from hyperdjango.admin import HyperAdmin

    app = HyperApp(title="My App", database="postgres://...", templates="templates")

    class User(Model):
        class Meta:
            table = "users"
        id: int = Field(primary_key=True, auto=True)
        name: str = Field()
        email: str = Field(default="")
        age: int = Field(ge=0, le=150, default=0)
        is_active: bool = Field(default=True)

    admin = HyperAdmin(app, prefix="/admin")
    admin.register(User)
    # Auto-generates:
    #   GET  /admin/              → dashboard (list of registered models)
    #   GET  /admin/user/         → list view (paginated, searchable, sortable)
    #   GET  /admin/user/add/     → create form
    #   POST /admin/user/add/     → create handler
    #   GET  /admin/user/{id}/    → edit form
    #   POST /admin/user/{id}/    → update handler
    #   POST /admin/user/{id}/delete/ → delete handler
"""

# ruff: noqa: F401  — public API re-exports

import contextlib
import hmac
import inspect
import re
import secrets
import time as _time
import typing
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any

from hyperdjango.admin.probes import probe_label_column
from hyperdjango.conf import get_setting
from hyperdjango.db.pgzig_connection import (
    DatabaseError,
    HierarchyError,
    is_undefined_table,
)
from hyperdjango.exceptions import require_path_param
from hyperdjango.immortal_compat import immortal
from hyperdjango.limits import bounded_int, bounded_row_id, max_limit, max_offset
from hyperdjango.logging import logger as _logger
from hyperdjango.native import fast_json_dumps, fast_json_loads, html_escape
from hyperdjango.types import JSONValue

ADMIN_SESSION_COOKIE = "hyper_admin_session"

# The bulk action every writable model is given: the admin's own row delete.
BUILTIN_DELETE_ACTION = "delete_selected"

# Session-hash verify cache lifetime (seconds). Short enough that a password
# change invalidates outstanding sessions within a few seconds, long enough to
# absorb the burst of requests that make up a single page render.
_HASH_VERIFY_TTL = 5.0

# list_filter DISTINCT options cache lifetime (seconds). Filter dropdowns tolerate
# slightly stale option sets, so a short window removes a per-render scan.
_FILTER_DISTINCT_TTL = 30.0

# DoS cap: maximum admin ?q search length. Matches the REST layer's 200-char
# limit — each searchable field is scanned with `::text ILIKE '%q%'`.
_ADMIN_MAX_SEARCH_LENGTH = 200

# The longest source text the prepopulate slug endpoint reads: a title or a
# name is far shorter, and the slug it becomes is cut to the field's length.
_SLUGIFY_TEXT_MAX = 1000

# FK <select> option cache lifetime (seconds). Same rationale as the filter cache:
# form dropdowns can serve slightly stale option lists to avoid a scan per render.
_FK_DISPLAY_VALUES_TTL = 30.0

_FK_DISPLAY_COLUMNS = ("name", "title", "username", "label", "email")

#: How many of the newest activity events the dashboard widget, the RBAC
#: overview and the activity page show.
_RECENT_ACTIVITY = 10
_ACTIVITY_PAGE = 100
_OBJECT_HISTORY = 50


async def _activity_rows(qs, limit: int) -> list[ActivityEvent]:
    """The newest ``limit`` events of ``qs`` (a read of the activity trail,
    scoped to the active tenant by :func:`~hyperdjango.audit.activity`). A
    read, and only a read.

    The trail's table is created from its model by the provisioning path
    (``hyper setup`` and ``ensure_rbac_tables``), never by a page render:
    a render that issued ``CREATE TABLE`` / ``CREATE INDEX`` took a DDL
    lock on every dashboard view and needed a CREATE privilege a serving
    role should not hold. A page showing it is optional in exactly one way —
    a table that has not been provisioned has no activity to show. Every
    other failure (the database unreachable, a broken statement) is an
    error, not an empty list.
    """
    try:
        return await qs.order_by("-id").limit(limit).all()
    except DatabaseError as exc:
        if not is_undefined_table(exc):
            raise
        return []


async def _recent_activity(db, limit: int = _RECENT_ACTIVITY) -> list[ActivityEvent]:
    """The newest events of the activity trail visible from here."""
    return await _activity_rows(activity().using(db), limit)


def _application_user_inlines(
    inlines: Sequence[InlineConfig],
    user_model: type,
    platform_models: tuple[type, ...],
) -> list[InlineConfig]:
    """An application's inlines for the platform user page, checked.

    Each names its foreign key to ``hyper_users`` (given, or detected), and a
    one-to-one, unique or sole-primary key caps the inline at one row — a
    profile is one row per
    account, and a second one offered on the form could only fail the UNIQUE
    key. Refused by name: an inline with no key to ``hyper_users`` (its rows
    would not be the account's), and one over a platform account or RBAC
    table, whose rows the platform's own inlines and writers already manage.
    """
    user_table = user_model._meta.table
    checked: list[InlineConfig] = []
    for inline in inlines:
        model = inline.model_class
        if model in platform_models:
            raise ValueError(
                f"register_auth_models(user_inlines=...): {model.__name__} is the "
                f"platform's own table; the user admin already manages it"
            )
        fk = inline.fk_field or _detect_fk_field(model, user_model)
        fmeta = model._meta.fields.get(fk) if fk is not None else None
        if fmeta is None or fmeta.foreign_key != user_table:
            raise ValueError(
                f"register_auth_models(user_inlines=...): {model.__name__} has no "
                f"foreign key to {user_table!r}"
                + (f" named {fk!r}" if inline.fk_field else "")
                + "; an inline on the user page holds rows of that account"
            )
        max_num = inline.max_num
        # A key that is the table's whole primary key is unique too: a
        # profile keyed BY the account's id (``id = Field(primary_key=True,
        # foreign_key=User)``) holds one row per account, like a one-to-one.
        sole_pk = fmeta.primary_key and not model._meta.is_composite_pk
        if fmeta.one_to_one or fmeta.unique or sole_pk:
            max_num = 1
        checked.append(replace(inline, fk_field=fk, max_num=max_num))
    return checked


def _application_user_actions(
    platform: list[Action], extra: Sequence[Action]
) -> list[Action]:
    """The user page's actions: the platform's, then the application's.

    A name the page already carries (the platform's, or the built-in delete)
    is refused by name: the list view finds an action by its name, so a second
    one would shadow the other.
    """
    actions = list(platform)
    taken = {action.name for action in actions} | {BUILTIN_DELETE_ACTION}
    for action in extra:
        if action.name in taken:
            raise ValueError(
                f"register_auth_models(user_actions=...): an action named "
                f"{action.name!r} is already on the user page"
            )
        taken.add(action.name)
        actions.append(action)
    return actions


def _inline_row_cap(inline: InlineConfig) -> int:
    """The most existing rows one inline shows: its ``max_num``, capped by
    the platform ceiling (``REQUEST_MAX_LIMIT``) that bounds every listing."""
    ceiling = max_limit()
    if inline.max_num is None:
        return ceiling
    return max(1, min(inline.max_num, ceiling))


async def _object_history(db, slug: str, pk: int) -> list[ActivityEvent]:
    """One object's activity trail (the events whose target is the row ``pk``
    of the model registered as ``slug``), newest first; empty only when the
    trail's table does not exist.

    A database that cannot be read is not an empty history: rendering "no
    history" for an outage tells the operator nothing was ever changed.
    """
    target = EntityRef(slug, pk)
    return await _activity_rows(
        activity().using(db).filter(target_type=target.type, target_id=target.key),
        _OBJECT_HISTORY,
    )


_LABEL_CANDIDATES = (
    "name",
    "username",
    "title",
    "display_name",
    "codename",
    "label",
    "email",
)
_COVERAGE_COUNT_KEYS = frozenset(("perm_count", "group_count", "user_count"))

_HOOK_ARITY_CACHE: dict = {}


def _hook_param_count(hook) -> int:
    """Parameter count of a save/delete hook, memoized per function.

    Hooks live for the process lifetime (registered on a ModelConfig), so their
    signature never changes — recomputing inspect.signature() on every request
    was pure overhead. Cached by the (hashable) function object.
    """
    n = _HOOK_ARITY_CACHE.get(hook)
    if n is None:
        n = len(inspect.signature(hook).parameters)
        _HOOK_ARITY_CACHE[hook] = n
    return n


def _optional_int(raw: str) -> int | None:
    """Parse an optional integer query param.

    Empty/absent → None. Present but non-numeric → ValueError (caller maps to a
    400). Keeps raw GET params from reaching ``int()`` unguarded and 500-ing.
    """
    if raw is None or raw == "":
        return None
    return int(raw)


def _json_field_text(value: object, annotation: TypeForm[object]) -> str:
    """The text a JSON column's textarea shows.

    A stored row's JSON columns reach the form already as their JSON text
    (``_stored_form_values``), and on the redisplay after a form error the
    value is whatever the browser posted — JSON text, possibly invalid, and
    possibly wrapped in the list a form body yields for a repeated key. Text
    is handed back unchanged so the person sees what they typed and can fix
    it. Anything else is a declared default, shown as its stored JSON form.
    """
    if isinstance(value, list):
        value = value[-1] if value else ""
    if isinstance(value, str):
        return value
    column = json_document_column(annotation)
    if column is None:
        return fast_json_dumps(value).decode()
    return _json_document_text(value, column)


def _parse_pk(pk) -> int | None:
    """Parse an integer path-param PK. Returns None for non-numeric input.

    The admin addresses rows by integer PK everywhere (int(pk) downstream), so a
    non-numeric ``/admin/<slug>/<id>/`` should be a clean 404, not a 500 from an
    uncaught ValueError.
    """
    try:
        return int(pk)
    except ValueError, TypeError:
        return None


from typing import TypeForm

from hyperdjango.admin.fields import (
    Action,
    AdminField,
    AdminWriteRefused,
    AuthorityWriter,
    Fieldset,
    InlineConfig,
    InlineWriter,
    ModelConfig,
    ThemeConfig,
    _introspect_model,
    _type_to_widget,
    json_document_column,
)
from hyperdjango.admin.templates import (
    _ADMIN_CSS,
    _PARTIAL_PARAMS,
    _PARTIAL_URL,
    _TEMPLATE_FOOTER,
    _TEMPLATE_HEADER,
    TEMPLATE_CACHE_DASHBOARD,
    TEMPLATE_CONFIRM_DELETE,
    TEMPLATE_DASHBOARD,
    TEMPLATE_DELETE_DIALOG,
    TEMPLATE_EFFECTIVE_PERMS,
    TEMPLATE_FIELD_ERROR,
    TEMPLATE_FIELD_VALID,
    TEMPLATE_FORM,
    TEMPLATE_GROUP_TREE,
    TEMPLATE_HISTORY,
    TEMPLATE_INLINE_ROW,
    TEMPLATE_INLINE_SECTION,
    TEMPLATE_LIST,
    TEMPLATE_LIST_PARTIAL,
    TEMPLATE_LOGIN,
    TEMPLATE_PERM_CHECK,
    TEMPLATE_RBAC_AUDIT,
    TEMPLATE_RBAC_DASHBOARD,
    TEMPLATE_RBAC_EXPORT,
)
from hyperdjango.admin.utils import (
    _coerce_value,
    _detect_fk_field,
    _force_tenant_column,
    _form_first,
    _form_scalars,
    _get_inline_fields,
    _json_document_text,
    _live_row_conditions,
    _safe_link_url,
    _stored_form_value,
    _stored_form_values,
    _validated_row,
)
from hyperdjango.audit import (
    SYSTEM_ACTOR,
    ActivityEvent,
    Actor,
    ActorVia,
    EntityRef,
    activity,
    record_activity,
)
from hyperdjango.auth.password_change import (
    ChosenPassword,
    PasswordAccount,
    change_password,
    choose_password,
    set_first_password,
)
from hyperdjango.auth.permissions import (
    GLOBAL_ROLE_COLUMNS,
    GroupKindError,
    PermissionChecker,
    live_authorization_stamp,
    model_perm_name,
    register_session_invalidation_hook,
    registered_rule_types,
    stale_authorization_stamp,
)
from hyperdjango.auth.sessions import (
    InMemorySessionStore,
    is_safe_redirect_url,
    session_auth_hash_with_key,
)
from hyperdjango.auth.user import (
    DEFAULT_GROUP_PRIORITY,
    ORG_ROLE_GROUP_PREFIX,
    parse_rule_config,
    rule_config_to_json,
)
from hyperdjango.auth.user import FieldPermission as AuthFieldPermission
from hyperdjango.auth.user import Group as AuthGroup
from hyperdjango.auth.user import GroupPermission as AuthGroupPermission
from hyperdjango.auth.user import ObjectPermission as AuthObjectPermission
from hyperdjango.auth.user import Permission as AuthPermission
from hyperdjango.auth.user import PermissionRule as AuthPermissionRule
from hyperdjango.auth.user import User as AuthUser
from hyperdjango.auth.user import UserGroup as AuthUserGroup
from hyperdjango.auth.user import UserPermission as AuthUserPermission
from hyperdjango.auth.validators import (
    PasswordSubject,
    PasswordValidationError,
)
from hyperdjango.cache import LocMemCache, get_cache
from hyperdjango.cache_adapters import TwoTierCache
from hyperdjango.database import defer_effect as _defer_effect
from hyperdjango.database import get_db as _get_db_fallback
from hyperdjango.mixins import VersionedMixin
from hyperdjango.models import ManyToManyField, _get_db_meta, row_id_ceiling
from hyperdjango.native._crypto import (
    sign_data_with_key,
    signing_key,
    verify_signed_data_with_key,
)
from hyperdjango.paginator import page_offset, page_window
from hyperdjango.postgres import TRIGRAM_OPCLASS
from hyperdjango.query import _get_model_by_table
from hyperdjango.query_cache import get_query_cache, invalidate_or_defer
from hyperdjango.ratelimit import RateLimitRule
from hyperdjango.response import Response, content_disposition_attachment
from hyperdjango.signing import admin_secret
from hyperdjango.slugs import SlugError, slugify
from hyperdjango.sqlident import validate_identifier
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.templating import TemplateEngine
from hyperdjango.tenancy import (
    TenantKey,
    active_tenant_key,
    inject_tenant_condition,
    tenant_where_suffix,
)
from hyperdjango.validation.core.fields import _MISSING, FieldInfo
from hyperdjango.validation.core.model import owned_store
from hyperdjango.validation.core.validator import ValidationErrors
from hyperdjango.write_authority import WriteAuthority

#: The largest id the account table's key holds: a session's or a form's user
#: id is bounded against it before it is bound.
_USER_ID_MAX = row_id_ceiling(AuthUser)

# ── Native telemetry (zero cost when disabled) ──────────────────────────────
#
# Counts admin write actions by (model_slug, action). Cardinality is bounded
# by the number of registered models × {add, change, delete} ≈ small. Read
# actions are intentionally NOT tracked here — the per-request HTTP metric
# from TelemetryMiddleware already covers /admin/<slug>/ list traffic.

_admin_actions_total = _tel_metrics.CounterVec(
    "hyperdjango_admin_actions_total",
    "HyperAdmin write actions by model and action.",
    label_names=("model", "action"),
)

# ── Global privileges: one authority, one writer ──────────────────────────
#
# "Is this caller staff" had five readers and two independent writers. The two
# writable answers were the hyper_users.is_staff column and membership of the
# "staff" RBAC role; both creation paths set them together and nothing kept
# them equal afterwards, while the admin offered two separate surfaces that
# each wrote one of them. Unchecking is_staff on a user's form therefore left
# their staff role intact: their sessions were dropped, they logged back in,
# build_session_data read their groups, and they passed Require.staff() again —
# de-escalation that looked like it worked.
#
# The role is the authority, because SessionUser.is_staff is derived from the
# groups frozenset and every guard, REST permission and template flag reads
# that. PermissionChecker.set_global_role is the one writer; both of this
# panel's surfaces go through it, and its login gate reads the role. The column
# remains as the hot-path read that same call keeps in step.

_GLOBAL_ROLE_BY_COLUMN: frozendict[str, str] = frozendict(
    {column: role for role, column in GLOBAL_ROLE_COLUMNS.items()}
)
# Holding either of these roles opens the admin panel's login gate. A superuser
# is admitted without a separate staff grant, which is what the column pair
# already meant to everything that read is_superuser first.
_ADMIN_LOGIN_ROLES = frozenset(GLOBAL_ROLE_COLUMNS)


# ── Field types, templates, and utilities imported from admin submodules ──
# See admin/fields.py, admin/templates.py, admin/utils.py

# ── Display decorator ────────────────────────────────────────────────────


def display(
    *,
    description: str | None = None,
    ordering: str | None = None,
    boolean: bool = False,
    empty_value: str | None = None,
):
    """Decorator for list_display callables to set display properties.

    Usage:
        @display(description="Full Name", ordering="last_name")
        def full_name(obj):
            return f"{obj['first_name']} {obj['last_name']}"

        @display(description="Active?", boolean=True)
        def is_active(obj):
            return obj.get("is_active", False)
    """

    def decorator(func):
        if description is not None:
            func._admin_description = description
        if ordering is not None:
            func._admin_ordering = ordering
        func._admin_boolean = boolean
        if empty_value is not None:
            func._admin_empty_value = empty_value
        return func

    return decorator


class _PermUser:
    """Minimal user identity handed to :class:`PermissionChecker`.

    The admin carries its signed-in user as a plain session dict, while the
    checker resolves permissions off an object exposing an ``id``. This adapter
    is that object.
    """

    def __init__(self, user_id):
        self.id = user_id


@dataclass(frozen=True)
class NavLink:
    """One extra entry in the admin's sidebar navigation.

    Args:
        label: The link text. Rendered escaped, like every other value.
        url: Where it points. Absolute, or already prefixed — the admin does not
            prepend its own prefix, so a link may leave the admin entirely.
    """

    label: str
    url: str


@dataclass(frozen=True, slots=True)
class UnindexedSearchColumn:
    """A column the changelist search scans with no trigram index declared.

    The search is ``col::text ILIKE '%q%'`` — a substring match, which only a
    ``gin_trgm_ops`` index serves; without one every search reads the whole
    table. Harmless on a small table, a full scan per keystroke on a large one.
    """

    model: str
    table: str
    column: str


def _trigram_indexed_columns(model_class: type) -> frozenset[str]:
    """The columns ``model_class`` declares a single-column trigram GIN index
    on — a ``Meta.indexes`` entry or a ``Meta.search`` trigram part."""
    return frozenset(
        index.fields[0]
        for index in model_class._meta.indexes
        if index.using == "gin"
        and len(index.fields) == 1
        and TRIGRAM_OPCLASS in index.opclasses
    )


def _refuse_read_only(config: ModelConfig, allow: str) -> Response | None:
    """The 405 a ``read_only`` model answers on a generic write path.

    Checked before the permission and CSRF gates and before the body is
    parsed: the refusal belongs to the model, not to the user, so a superuser
    gets it too and nothing about the request can change it. ``allow`` is what
    the same URL does accept (``Allow`` header). A module function, not a
    staticmethod reached through the admin instance, so the handlers that call
    it per request read a plain global.
    """
    if not config.read_only:
        return None
    return Response.error(
        405,
        f"{config.name} is read-only in the admin: its rows change only "
        f"through the actions registered for it.",
        headers={"Allow": allow},
    )


def _refuse_generic_write(
    config: ModelConfig, verb: str, allow: str
) -> Response | None:
    """The 405 a generic write path answers when the model forbids it.

    A read-only model refuses every one (:func:`_refuse_read_only`). A model
    written through its ``Meta.write_authority`` refuses each generic write
    its registration did not route to an authority verb: ``verb`` is the
    :class:`AuthorityWriter` slot the path needs (``add``, ``change``,
    ``delete``) or ``""`` for a path that is never routed (list_editable).
    """
    refused = _refuse_read_only(config, allow)
    if refused is not None:
        return refused
    authority = config.model_class._meta.write_authority
    if authority is None or not authority.whole_table:
        # A column-scoped authority owns only its columns, which the add and
        # change paths hand to it; the row itself is written generically.
        return None
    writer = config.authority_writer
    routed = {
        "add": writer.add,
        "change": writer.change,
        "delete": writer.delete,
    }.get(verb)
    if routed is not None:
        return None
    return Response.error(
        405,
        f"{config.name} is written only by its write authority; the admin "
        f"has no {verb or 'generic'} write for it.",
        headers={"Allow": allow},
    )


# The refusals an authority writer raises and the admin shows on the form: an
# actor who may not make the change, a hierarchy loop the table refuses, a
# group-kind mix the checker refuses.
_FORM_REFUSALS = (AdminWriteRefused, HierarchyError, GroupKindError)

# The user form's virtual password field. It is never a column: on an edit the
# save hook leaves the validated ChosenPassword under it and the user row's
# change writer takes it off before the row is written.
_NEW_PASSWORD_FIELD = "_new_password"


def _refusal_status(exc: Exception) -> int:
    """The status a refused admin write answers with."""
    if isinstance(exc, AdminWriteRefused):
        return exc.status
    return 409


def _refusal_message(exc: Exception) -> str:
    if isinstance(exc, AdminWriteRefused):
        return exc.message
    return str(exc)


def _acting_admin(request) -> dict[str, object]:
    """The signed-in administrator's session data (a dict), set per request."""
    return request._admin_user or {}


def _acting_superuser(request) -> bool:
    """Whether the acting administrator is a superuser. Fail closed."""
    return bool(_acting_admin(request).get("is_superuser"))


def acting_admin_id(request) -> int | None:
    """The acting administrator's user id (the session's ``id``, the one key
    a session names its account by), for attributing
    what an action writes; ``None`` when the request carries none."""
    admin_user = _acting_admin(request)
    raw = admin_user.get("id")
    if raw is None:
        return None
    return bounded_row_id(raw, name="admin session user id", hi=_USER_ID_MAX)


def acting_admin_actor(request) -> Actor:
    """The acting administrator as the activity trail records an actor: the
    session's account (``via=session``) under its session username, or
    nobody when the request carries no administrator."""
    user_id = acting_admin_id(request)
    if user_id is None:
        return SYSTEM_ACTOR
    username = _acting_admin(request).get("username")
    return Actor(
        id=user_id,
        via=ActorVia.SESSION,
        username=username if isinstance(username, str) else "",
    )


def _split_owned(
    config: ModelConfig, values: dict[str, object], *, fill_defaults: bool
) -> dict[str, object]:
    """Take the columns a column-scoped write authority owns out of ``values``.

    Returns them, for the authority's ``columns`` verb. With ``fill_defaults``
    (an INSERT, which must name every column it needs) each owned column is
    put back at its field's declared default — a default grants nothing.
    """
    if not config.owned_columns:
        return {}
    owned = {name: values.pop(name) for name in config.owned_columns if name in values}
    if fill_defaults:
        fields = config.model_class.model_fields
        for name in config.owned_columns:
            values[name] = fields[name].default
    return owned


# ── HyperAdmin ───────────────────────────────────────────────────────────


class HyperAdmin:
    """Auto-generated CRUD admin for HyperApp models.

    Introspects Model field annotations and generates:
    - Dashboard (list of registered models)
    - List view (paginated, searchable, sortable)
    - Add form (create new instances)
    - Edit form (update existing instances)
    - Delete handler
    """

    def __init__(
        self,
        app,
        prefix="/admin",
        title="HyperAdmin",
        secret_key=None,
        require_auth=True,
    ):
        self.app = app
        self.prefix = prefix.rstrip("/")
        self.title = title
        self._models: dict[str, ModelConfig] = {}
        self._engine = None
        if secret_key is None:
            # The deployment's secret: ADMIN_SECRET when configured, else
            # SECRET_KEY, derived for the panel — the same in every process and
            # across restarts, refused by name outside DEBUG when neither is
            # set. Reading ADMIN_SECRET's registered default handed every
            # process a different random key, so an admin session signed by
            # one worker was refused by the next.
            secret_key = admin_secret()
        self._secret_key = secret_key
        # The key bytes every admin request signs and verifies with — the
        # session cookie, the CSRF token, the session auth hash — derived
        # ONCE here and pinned, so no request re-encodes the secret string.
        self._signing_key = signing_key(secret_key)
        self._require_auth = require_auth
        self._themes: dict[str, ThemeConfig] = {}  # Custom themes registry
        self._perm_checker = None  # Lazy init
        self._session_store = (
            None  # Lazy init (in-memory fallback, db-backed in production)
        )
        self._db_session_store = None  # Database-backed store
        # Session-hash verify cache: session_id -> monotonic expiry. A hit means
        # the session's stored auth hash matched the live password_hash recently,
        # so we can skip the per-request DB round trip until the TTL lapses.
        self._hash_verify_cache: dict[str, float] = {}
        # list_filter DISTINCT options cache: (sql, params) -> (expiry, options)
        self._filter_distinct_cache: dict[tuple, tuple[float, list]] = {}
        # Resolved template cache: (slug, view_type) -> (path_or_None, mtime, source)
        self._template_cache: dict[tuple, tuple] = {}
        # M2M target display-column cache: (slug, field_name) -> display_col
        self._m2m_display_col_cache: dict[tuple, str] = {}
        # FK <select> option cache: fk_table -> (expiry, base_cache, choices)
        self._fk_display_values_cache: dict[str, tuple[float, dict, list]] = {}
        # Extra sidebar entries, rendered under Navigation after the dashboard
        # link. The one extension point for pages the admin did not generate.
        self._nav_links: list[NavLink] = []
        self._has_auth_models = False  # Set by register_auth_models()
        self._has_cache_dashboard = False  # Set by register_cache_dashboard()

        # The panel is a human surface: every page it serves is HTML, and so is
        # every one of its 400/403/404 bodies. Declaring it keeps the generated
        # OpenAPI document from describing those pages as JSON operations with
        # the shared JSON Error component on their failures.
        app.router.mark_html_surface(self.prefix)
        # The panel checks its own CSRF token on every write (bound to its own
        # session cookie, ``_enforce_post_security``), so it tells the stack's
        # CSRF layer to stand aside under its prefix — whatever prefix it was
        # mounted at, and whatever exemptions the application passed.
        app.router.mark_csrf_owned(self.prefix)

        # Register routes
        app.router.add("GET", f"{self.prefix}/", self._dashboard)
        app.router.add("GET", f"{self.prefix}/login/", self._login_page)
        app.router.add("POST", f"{self.prefix}/login/", self._login_handler)
        app.router.add("GET", f"{self.prefix}/logout/", self._logout_handler)

    @property
    def engine(self):
        """Lazy-init template engine for rendering."""
        if self._engine is None:
            self._engine = TemplateEngine(template_dir=".")
        return self._engine

    @property
    def nav_links(self) -> list[NavLink]:
        """The extra sidebar entries, in the order they were added.

        Empty unless something added one, so an admin that wants no extra
        navigation renders exactly what it always did.
        """
        return list(self._nav_links)

    def add_nav_link(self, label: str, url: str) -> NavLink:
        """Add a sidebar entry pointing at a page the admin did not generate.

        The extension point for custom admin views — a ``model_action`` page, a
        dashboard of your own, a link out to another service — which otherwise
        have no way into the navigation. Re-adding the same label and URL is a
        no-op, so registration that runs twice does not double the entry.

        Usage:
            admin.add_nav_link("Switch organization", "/admin/organizations/switcher/")
        """
        link = NavLink(label=label, url=url)
        if link not in self._nav_links:
            self._nav_links.append(link)
        return link

    def register_theme(self, theme: ThemeConfig):
        """Register a custom theme for the admin UI.

        Custom themes add CSS variable overrides accessible via the theme toggle.
        Built-in light/dark themes are always available.

        Args:
            theme: ThemeConfig with name, label, and css_vars dict.

        Usage:
            admin.register_theme(ThemeConfig(
                name="brand",
                label="Brand Purple",
                css_vars={"--primary": "#7c3aed"},
            ))
        """
        self._themes[theme.name] = theme

    def get_theme_css(self, theme_name: str) -> str:
        """Generate CSS for a registered custom theme."""
        theme = self._themes.get(theme_name)
        if theme is None:
            return ""
        props = " ".join(f"{k}: {v};" for k, v in theme.css_vars.items())
        return f'[data-theme="{theme.name}"] {{ {props} }}'

    @property
    def registered_themes(self) -> list[ThemeConfig]:
        """Get all registered custom themes."""
        return list(self._themes.values())

    @property
    def model_configs(self) -> tuple[ModelConfig, ...]:
        """Every registered model's configuration, in registration order."""
        return tuple(self._models.values())

    def unindexed_search_columns(self) -> list[UnindexedSearchColumn]:
        """The columns this admin's changelist search scans with no trigram
        index declared (``hyper doctor`` perf/admin_search_indexes reports
        them). Declare one with ``Meta.search`` (a trigram part) or
        ``Index(fields=(col,), using="gin", opclasses=("gin_trgm_ops",))``;
        or narrow ``search_fields`` to the columns worth searching."""
        gaps: list[UnindexedSearchColumn] = []
        for config in self._models.values():
            model_class = config.model_class
            indexed = _trigram_indexed_columns(model_class)
            gaps.extend(
                UnindexedSearchColumn(
                    model=model_class.__name__,
                    table=model_class._meta.table,
                    column=column,
                )
                for column in config.searchable_fields
                if column not in indexed
            )
        return gaps

    def register(
        self,
        model_class,
        *,
        list_display=None,
        search_fields=None,
        ordering=None,
        per_page=25,
        readonly_fields=None,
        exclude_fields=None,
        slug=None,
        fieldsets=None,
        list_filter=None,
        list_editable=None,
        actions=None,
        list_display_callables=None,
        save_hooks=None,
        delete_hooks=None,
        list_template=None,
        form_template=None,
        delete_template=None,
        media_css=None,
        media_js=None,
        formfield_overrides=None,
        inlines=None,
        prepopulated_fields=None,
        date_hierarchy=None,
        # Dynamic per-request hooks
        get_queryset=None,
        get_readonly_fields=None,
        get_fieldsets=None,
        get_list_display=None,
        get_search_results=None,
        get_form=None,
        can_view=True,
        read_only=False,
        # View control
        list_display_links=None,
        view_on_site=None,
        response_add="list",
        response_change="list",
        response_delete="list",
        empty_value_display="-",
        save_as=False,
        save_on_top=False,
        show_full_result_count=True,
        sortable_by=None,
        radio_fields=None,
        raw_id_fields=None,
        autocomplete_fields=None,
        preserve_filters=True,
        filter_horizontal=None,
        on_add=None,
        on_change=None,
        on_delete=None,
        authority_writer=None,
        actions_provider=None,
    ):
        """Register a Model for admin CRUD.

        Args:
            model_class: HyperApp Model subclass
            list_display: field names (and callable names) to show in list view
            search_fields: field names to search
            ordering: default sort field (prefix with - for descending)
            per_page: items per page in list view
            readonly_fields: fields that can't be edited
            exclude_fields: fields hidden from forms
            slug: URL slug (default: lowercase model name)
            fieldsets: list of Fieldset for grouped form layout
            list_filter: field names for sidebar filter dropdowns
            list_editable: field names editable inline in list view
            actions: list of Action for bulk operations
            save_hooks: list of async callable(values, is_edit) → values, called before save
            delete_hooks: list of async callable(pk) → None, called before delete
            list_template: override template for list view (file path or string)
            form_template: override template for add/edit form (file path or string)
            delete_template: override template for delete confirmation (file path or string)
            media_css: list of CSS file paths to inject in <head>
            media_js: list of JS file paths to inject in <head>
            formfield_overrides: dict mapping Python type → widget config override
            inlines: list of InlineConfig for editing related objects on parent form
            get_queryset: async callable(request) → dict|None for row filtering
            get_readonly_fields: callable(request, obj|None) → list[str]
            get_fieldsets: callable(request, obj|None) → list[Fieldset]
            get_list_display: callable(request) → list[str]
            get_search_results: async callable(request, conditions, term) → dict|None
            get_form: callable(request, obj|None) → dict with fields/required overrides
            can_view: allow view-only access (default True)
            read_only: refuse the generic add / change / delete /
                list_editable / bulk-delete writes for every user (405), for a
                model whose rows have one write authority elsewhere; its
                ``actions`` and ``model_action`` pages stay the way to change
                it. Incompatible with ``list_editable``, ``inlines`` and
                ``save_as``, which are generic write surfaces.
            list_display_links: which columns link to edit (None = no links, default = first)
            view_on_site: callable(obj_dict) → str URL for 'View on site' link
            response_add/change/delete: "list"|"continue"|"add"|callable(request,obj)→url
            empty_value_display: string shown for NULL/empty values (default "-")
            save_as: show "Save as new" button on edit form
            save_on_top: show save buttons at top of form
            show_full_result_count: show total count on filtered list views
            sortable_by: restrict which columns are sortable (None = all)
            radio_fields: dict {"field": "horizontal"|"vertical"} for radio button rendering
            raw_id_fields: FK fields shown as plain number input
            autocomplete_fields: FK fields with HTMX autocomplete (None = all FKs)
            preserve_filters: keep filter state across edit navigation
            on_add/on_change/on_delete: async callbacks after DB write + audit log
            authority_writer: for a model with ``Meta.write_authority``, the
                service verbs the admin writes it through (AuthorityWriter).
                A whole-table declarer registered without one is read-only; a
                column-scoped one shows its owned columns read-only.
            actions_provider: () -> list[Action], asked per request for
                actions whose set changes after registration.
        """
        model_slug = slug or model_class.__name__.lower()
        fields = _introspect_model(model_class)

        # Meta.write_authority: the table has one writer, so no generic writer
        # of this admin writes it behind that writer's back.
        authority: WriteAuthority | None = model_class._meta.write_authority
        owned_columns: frozenset[str] = frozenset()
        if authority is not None:
            if authority.columns:
                if authority_writer is None or authority_writer.columns is None:
                    # Nothing routes the owned columns, so the form shows them
                    # and never writes them.
                    readonly_fields = [
                        *(readonly_fields or []),
                        *sorted(authority.columns - set(readonly_fields or [])),
                    ]
                else:
                    owned_columns = authority.columns
            elif authority_writer is None:
                read_only = True
            generic = [
                name
                for name, present in (
                    ("list_editable", bool(list_editable)),
                    ("save_as", bool(save_as)),
                )
                if present
            ]
            if generic and not read_only:
                raise ValueError(
                    f"Admin configuration errors for {model_class.__name__}:\n"
                    f"  - {model_class.__name__} is written only by "
                    f"{authority.label} (Meta.write_authority), so "
                    f"{', '.join(generic)} (a generic write surface) cannot be "
                    f"declared on it"
                )
        # A column declared editable=False is shown, never written by the
        # generic form — the rule ModelSerializer, ModelForm and the
        # class-based views apply — unless it is an owned column the
        # registration routes to its write authority.
        excluded = set(exclude_fields or [])
        fixed = [
            name
            for name, fmeta in model_class._meta.fields.items()
            if not fmeta.editable
            and not fmeta.auto
            and name not in owned_columns
            and name not in excluded
            and name not in (readonly_fields or [])
        ]
        if fixed:
            readonly_fields = [*(readonly_fields or []), *fixed]
        for inline in inlines or []:
            inline_authority = inline.model_class._meta.write_authority
            if (
                inline_authority is not None
                and inline_authority.whole_table
                and inline.writer is None
            ):
                raise ValueError(
                    f"Admin configuration errors for {model_class.__name__}:\n"
                    f"  - inline {inline.model_class.__name__} is written only by "
                    f"{inline_authority.label} (Meta.write_authority); give the "
                    f"InlineConfig a writer=InlineWriter(...) that calls it"
                )
            # An authority that owns SOME columns: the inline's generic writes
            # would write those columns too, so it may show only the others.
            if (
                inline_authority is not None
                and not inline_authority.whole_table
                and inline.writer is None
            ):
                shown = (
                    set(inline.fields)
                    if inline.fields
                    else set(inline.model_class._meta.fields)
                )
                owned_shown = sorted(shown & inline_authority.columns)
                if owned_shown:
                    raise ValueError(
                        f"Admin configuration errors for {model_class.__name__}:\n"
                        f"  - inline {inline.model_class.__name__} would write "
                        f"{owned_shown}, which {inline_authority.label} owns "
                        f"(Meta.write_authority); list the inline's other fields "
                        f"in fields=[...], or give it a writer=InlineWriter(...)"
                    )

        # Every model gets the built-in delete action, and it goes LAST — after
        # whatever the application declared. It is the one irreversible entry in
        # the menu and the only one with no undo, so the position a mis-click
        # lands on, and the one the keyboard reaches first, belongs to the safe
        # actions an operator is far more likely to want. A model that declares
        # the delete action itself keeps the position it chose.
        all_actions = list(actions or [])
        has_delete = any(a.name == BUILTIN_DELETE_ACTION for a in all_actions)
        # A read-only model has no generic delete at all, so it is not offered;
        # nor is it for an authority-written model whose writer has no delete.
        routed_delete = (
            authority is None
            or not authority.whole_table
            or (authority_writer is not None and authority_writer.delete is not None)
        )
        if not has_delete and not read_only and routed_delete:
            all_actions.append(
                Action(
                    name=BUILTIN_DELETE_ACTION,
                    label="Delete selected",
                    handler=self._builtin_delete_action,
                    confirm=True,
                    permission="delete",
                )
            )

        # System checks — validate config at registration time
        field_names = {f.name for f in fields}
        self._check_config(
            model_class.__name__,
            field_names,
            list_display=list_display,
            search_fields=search_fields,
            list_filter=list_filter,
            list_editable=list_editable,
            readonly_fields=readonly_fields,
            fieldsets=fieldsets,
        )
        if read_only:
            surfaces = [
                name
                for name, present in (
                    ("list_editable", bool(list_editable)),
                    ("inlines", bool(inlines)),
                    ("save_as", bool(save_as)),
                )
                if present
            ]
            if surfaces:
                raise ValueError(
                    f"Admin configuration errors for {model_class.__name__}:\n"
                    f"  - read_only refuses every generic write, so "
                    f"{', '.join(surfaces)} (a generic write surface) cannot be "
                    f"declared on it"
                )

        config = ModelConfig(
            model_class=model_class,
            slug=model_slug,
            name=model_class.__name__,
            fields=fields,
            list_display=list_display,
            search_fields=search_fields,
            ordering=ordering,
            per_page=per_page,
            readonly_fields=readonly_fields or [],
            exclude_fields=exclude_fields or [],
            fieldsets=fieldsets,
            list_filter=list_filter or [],
            list_editable=list_editable or [],
            actions=all_actions,
            list_display_callables=list_display_callables or {},
            save_hooks=save_hooks or [],
            delete_hooks=delete_hooks or [],
            list_template=list_template,
            form_template=form_template,
            delete_template=delete_template,
            media_css=media_css or [],
            media_js=media_js or [],
            formfield_overrides=formfield_overrides or {},
            inlines=inlines or [],
            prepopulated_fields=prepopulated_fields or {},
            date_hierarchy=date_hierarchy,
            get_queryset=get_queryset,
            get_readonly_fields=get_readonly_fields,
            get_fieldsets=get_fieldsets,
            get_list_display=get_list_display,
            get_search_results=get_search_results,
            get_form=get_form,
            can_view=can_view,
            read_only=read_only,
            authority_writer=authority_writer,
            owned_columns=owned_columns,
            actions_provider=actions_provider,
            list_display_links=list_display_links,
            view_on_site=view_on_site,
            response_add=response_add,
            response_change=response_change,
            response_delete=response_delete,
            empty_value_display=empty_value_display,
            save_as=save_as,
            save_on_top=save_on_top,
            show_full_result_count=show_full_result_count,
            sortable_by=sortable_by,
            radio_fields=radio_fields or {},
            raw_id_fields=raw_id_fields or [],
            autocomplete_fields=autocomplete_fields,
            preserve_filters=preserve_filters,
            filter_horizontal=filter_horizontal or [],
            on_add=on_add,
            on_change=on_change,
            on_delete=on_delete,
        )

        # Auto-detect FK fields for inlines
        for inline in config.inlines:
            if inline.fk_field is None:
                inline.fk_field = _detect_fk_field(inline.model_class, model_class)

        self._models[model_slug] = config

        # Register CRUD routes
        p = self.prefix
        aw = self._auth_wrap
        self.app.router.add(
            "GET", f"{p}/{model_slug}/", aw(self._make_list_view(config))
        )
        self.app.router.add(
            "POST", f"{p}/{model_slug}/", aw(self._make_list_action_handler(config))
        )
        self.app.router.add(
            "GET", f"{p}/{model_slug}/add/", aw(self._make_add_view(config))
        )
        self.app.router.add(
            "POST", f"{p}/{model_slug}/add/", aw(self._make_add_handler(config))
        )
        self.app.router.add(
            "GET", f"{p}/{model_slug}/{{id}}/", aw(self._make_edit_view(config))
        )
        self.app.router.add(
            "POST", f"{p}/{model_slug}/{{id}}/", aw(self._make_edit_handler(config))
        )
        self.app.router.add(
            "POST",
            f"{p}/{model_slug}/{{id}}/delete/",
            aw(self._make_delete_handler(config)),
        )
        # list_editable save endpoint
        if config.list_editable:
            self.app.router.add(
                "POST",
                f"{p}/{model_slug}/save-list/",
                aw(self._make_save_list_handler(config)),
            )
        # HTMX endpoints
        self.app.router.add(
            "GET", f"{p}/{model_slug}/partial/", aw(self._make_partial_view(config))
        )
        self.app.router.add(
            "POST",
            f"{p}/{model_slug}/validate/",
            aw(self._make_validate_handler(config)),
        )
        self.app.router.add(
            "GET",
            f"{p}/{model_slug}/autocomplete/",
            aw(self._make_autocomplete_handler(config)),
        )
        # The prepopulate script asks the server for a slug: one rule.
        if config.prepopulated_fields:
            self.app.router.add(
                "GET",
                f"{p}/{model_slug}/slugify/",
                aw(self._make_slugify_handler(config)),
            )
        self.app.router.add(
            "GET",
            f"{p}/{model_slug}/{{id}}/confirm-delete/",
            aw(self._make_confirm_delete_dialog(config)),
        )
        # History view
        self.app.router.add(
            "GET",
            f"{p}/{model_slug}/{{id}}/history/",
            aw(self._make_history_view(config)),
        )
        # Inline row endpoint (HTMX — returns a single form row)
        if config.inlines:
            self.app.router.add(
                "GET",
                f"{p}/{model_slug}/inline-row/",
                aw(self._make_inline_row_handler(config)),
            )

        return config

    def model_action(
        self,
        slug: str,
        action_name: str,
        method: str = "POST",
        permission: str | None = None,
    ):
        """Decorator to register a custom URL endpoint under a model's admin section.

        Usage:
            @admin.model_action("order", "ship", method="POST")
            async def ship_order(request, pk):
                ...

            @admin.model_action("report", "export", method="GET")
            async def export_report(request):
                ...

        Registers URL: {prefix}/{slug}/{pk}/{action_name}/ (if handler accepts pk)
                    or: {prefix}/{slug}/{action_name}/ (if handler has no pk param)

        SECURITY: mutating actions (method POST/PUT/PATCH/DELETE) are routed
        through the same ``_enforce_post_security`` the built-in add/edit/delete
        handlers use — CSRF HMAC verification plus a per-model permission check —
        so a developer-registered mutating endpoint can no longer bypass CSRF or
        the model's permission gate with only an is_staff check. ``permission``
        selects the per-model flag enforced (``"can_add"``, ``"can_change"``
        (default), ``"can_delete"``, ``"can_view"``); it applies when ``slug`` is
        a registered admin model. For a mutating action on a NON-model slug
        (e.g. a "report" endpoint) there is no per-model perm to check, so CSRF
        alone is enforced on top of the staff gate. GET (and other non-mutating)
        actions stay is_staff/view-gated exactly as before — the handler calling
        convention is unchanged in every case (``handler(request)``; path params
        via ``request.path_params``).
        """
        method_u = method.upper()
        is_mutating = method_u in ("POST", "PUT", "PATCH", "DELETE")
        required_perm = permission or "can_change"

        def decorator(func):
            params = inspect.signature(func).parameters
            has_pk = "pk" in params or "id" in params
            if has_pk:
                path = f"{self.prefix}/{slug}/{{id}}/{action_name}/"
            else:
                path = f"{self.prefix}/{slug}/{action_name}/"
            if is_mutating:
                wrapped = self._auth_wrap_action(func, slug, required_perm)
            else:
                wrapped = self._auth_wrap(func)
            self.app.router.add(method_u, path, wrapped)
            return func

        return decorator

    def register_auth_models(
        self,
        *,
        user_inlines: Sequence[InlineConfig] = (),
        user_actions: Sequence[Action] = (),
    ):
        """Register User, Group, Permission for self-managing admin.

        The admin can manage its own users, groups, and permissions.
        Users get a special password change handler (never show raw hash).

        ``user_inlines`` is how an application puts what IT knows about an
        account on the platform's user page, rather than registering it as a
        separate model an operator has to find: a profile model with a
        ``OneToOneField(User)`` (shown as at most one row) or any model with a
        foreign key to ``hyper_users`` (its rows). Each must point at
        ``hyper_users``, may not be one of the platform's own account or RBAC
        tables (their writers are the platform's), and obeys its own
        ``Meta.write_authority`` the way every inline does. The user row's
        columns stay the platform's: password through ``change_password``,
        privileges through the permission checker.

        ``user_actions`` are an application's bulk actions on the same page,
        run over the selected accounts' ids after the platform's own — the
        moderation actions ``make_timeline_actions`` builds for a model whose
        timeline is keyed by the account id, so an operator bans or mutes a
        person from the one page that manages them. An action whose name the
        page already uses is refused by name.
        """
        User, Group, Permission = AuthUser, AuthGroup, AuthPermission
        UserGroup, GroupPermission = AuthUserGroup, AuthGroupPermission
        UserPermission = AuthUserPermission
        extra_user_inlines = _application_user_inlines(
            user_inlines,
            User,
            (User, Group, Permission, UserGroup, GroupPermission, UserPermission),
        )

        # ── User management ──────────────────────────────────────────────
        async def escalation_guard(request, values, is_edit, obj):
            """Prevent non-superuser staff from escalating is_superuser/is_staff.

            On edit: if the current admin user is not superuser, strip any
            changes to is_superuser and is_staff (preserve original values).
            On add: non-superusers cannot create superusers or staff.

            The acting user is read from ``request._admin_user`` (set per-request
            during auth) rather than any instance-level slot. Under free-threaded
            / concurrent execution a shared instance slot could be overwritten by
            another request between auth and save, so the guard MUST rely solely
            on the request that is being processed. Fail closed: an unknown or
            missing user is treated as a non-superuser.
            """
            # _admin_user is session data (a dict), set per-request during auth —
            # dict access, consistent with _get_model_perms/_load_user_permissions.
            current_user = request._admin_user
            is_current_superuser = bool(
                current_user and current_user.get("is_superuser")
            )

            if not is_current_superuser:
                if is_edit:
                    # Restore the original privilege flags from the live row
                    # (``obj``). The auto ``id`` is stripped from ``values`` by
                    # _parse_form_data, so ``values.get("id")`` is always None —
                    # ``obj`` is the only carrier of the real id + original flags.
                    # Fail closed: if the live row can't be resolved, force both
                    # flags off rather than trusting attacker-submitted values.
                    orig = obj if isinstance(obj, dict) else None
                    if orig is None or orig.get("id") is None:
                        values["is_superuser"] = False
                        values["is_staff"] = False
                    else:
                        values["is_superuser"] = orig.get("is_superuser", False)
                        values["is_staff"] = orig.get("is_staff", False)
                else:
                    # Non-superuser cannot create superusers OR staff
                    values["is_superuser"] = False
                    values["is_staff"] = False
            return values

        async def hash_password_hook(values, is_edit):
            """Validate a submitted password; a new user without one is unusable.

            The operator's new password meets the same validators a user's own
            change does (length, common list, similarity to the account's own
            names), and a refused one re-renders the form — here, before the
            save's transaction opens. A new account's first password is hashed
            into the row being inserted. An existing account's new password is
            left on the form's values as the validated ``ChosenPassword``;
            ``change_user_row`` hands it to ``change_password`` inside the
            save's transaction, which writes it and, once it has committed,
            ends the account's sessions and records the change.
            """
            raw = values.pop(_NEW_PASSWORD_FIELD, None)
            if raw:
                try:
                    chosen = choose_password(
                        raw,
                        PasswordSubject(
                            username=str(values.get("username") or ""),
                            email=str(values.get("email") or ""),
                            first_name=str(values.get("first_name") or ""),
                            last_name=str(values.get("last_name") or ""),
                        ),
                    )
                except PasswordValidationError as exc:
                    raise AdminWriteRefused(
                        "; ".join(exc.messages), status=400
                    ) from exc
                if is_edit:
                    values[_NEW_PASSWORD_FIELD] = chosen
                else:
                    values["password_hash"] = chosen.password_hash
            elif not is_edit:
                # New user without password → unusable
                if "password_hash" not in values or not values["password_hash"]:
                    values["password_hash"] = ""
            return values

        async def change_user_row(request, pk, values, stored):
            """The edit form's write of a user row: a new password is a change.

            The row's ordinary columns are written as every admin edit writes
            them; a new password goes through ``change_password``, in the same
            transaction, so the password and the rest of the form commit
            together or not at all, and the account's sessions end — and
            ``PASSWORD_CHANGED`` is recorded — only once they have.
            """
            chosen = values.pop(_NEW_PASSWORD_FIELD, None)
            await self._update_row(self._models["users"], pk, values, request=request)
            if chosen is not None:
                await change_password(
                    PasswordAccount(user_id=int(pk)),
                    chosen,
                    db=self._get_db(),
                    via="changed via admin",
                )

        # ── The permission checker is the writer of every RBAC row ───────
        #
        # The user's privilege columns, the role and permission grants, the
        # group rows and their hierarchy are each declared with
        # Meta.write_authority = PermissionChecker, so the admin writes them
        # through the checker's verbs — audited, attributed to the acting
        # administrator, raising the policy generation and ending the sessions
        # that froze the old answer — and a grant is a superuser's act: a staff
        # user who may edit users or groups cannot confer a role or a
        # permission (on themselves or anyone), nor re-parent or rename a group.

        def _checker(request) -> PermissionChecker:
            return PermissionChecker(self._get_db(), actor=acting_admin_actor(request))

        def _require_superuser(request, what: str) -> None:
            if not _acting_superuser(request):
                raise AdminWriteRefused(f"Only a superuser can {what}.", status=403)

        async def route_user_privileges(request, pk, owned, stored):
            """Write the form's privilege flags through the permission checker.

            ``stored`` is the row as it was (None on add, when the row was just
            inserted at the defaults). Only a flag that moves is written:
            ``is_staff``/``is_superuser`` by ``set_global_role`` (the role and
            its column together), ``is_active`` by ``set_active``. The escalation
            guard has already put a non-superuser's privilege flags back to the
            stored values; a non-superuser may not change a superuser's
            ``is_active`` either.

            The password column is owned too. On an add it carries the new
            account's first password, hashed by ``hash_password_hook`` and
            written by ``set_first_password`` into the row just inserted with
            none; an edit's new password never reaches here — the hook leaves it
            for ``change_user_row``.
            """
            owned = dict(owned)
            first_hash = owned.pop("password_hash", "")
            if first_hash and stored is None:
                await set_first_password(
                    int(pk), ChosenPassword(first_hash), db=self._get_db()
                )
            fields = User.model_fields
            before = {
                name: (stored.get(name) if stored is not None else fields[name].default)
                for name in owned
            }
            moved = {
                name: bool(value)
                for name, value in owned.items()
                if bool(value) != bool(before[name])
            }
            if not moved:
                return
            if (
                "is_active" in moved
                and stored is not None
                and stored.get("is_superuser")
            ):
                _require_superuser(request, "activate or deactivate a superuser")
            checker = _checker(request)
            for column, role in _GLOBAL_ROLE_BY_COLUMN.items():
                if column in moved:
                    _require_superuser(request, f"grant or revoke the {role} role")
                    await checker.set_global_role(int(pk), role, moved[column])
            if "is_active" in moved:
                await checker.set_active(int(pk), moved["is_active"])

        async def _permission_row(permission_id) -> Permission:
            row = (
                await Permission.objects.using(self._get_db())
                .filter(id=int(permission_id))
                .first()
            )
            if row is None:
                raise AdminWriteRefused(
                    f"permission {permission_id} does not exist", status=400
                )
            return row

        async def _privileged_role(group_id, scope: TenantKey | None) -> str | None:
            """The global privilege role (staff, superuser) a grant names, if
            any: those go through set_global_role, which moves the role and the
            column it projects onto together."""
            if scope is not None:
                return None
            group = (
                await Group.objects.using(self._get_db())
                .filter(id=int(group_id))
                .first()
            )
            if group is None or group.tenant_id is not None:
                return None
            if group.name in _GLOBAL_ROLE_BY_COLUMN.values():
                return group.name
            return None

        async def add_user_role(request, parent_pk, values):
            _require_superuser(request, "grant a role")
            group_id = values.get("group_id")
            if group_id in (None, ""):
                return
            checker = _checker(request)
            role = await _privileged_role(group_id, None)
            try:
                if role is not None:
                    await checker.set_global_role(int(parent_pk), role, True)
                else:
                    await checker.grant_role(int(parent_pk), int(group_id))
            except ValueError as exc:
                raise AdminWriteRefused(str(exc), status=400) from exc

        async def remove_user_role(request, parent_pk, stored):
            _require_superuser(request, "revoke a role")
            checker = _checker(request)
            # The scope the membership was granted in, kind and id: revoking it
            # by the id alone would reach another kind of tenant sharing it.
            scope = TenantKey.stored(stored.get("tenant_kind"), stored.get("tenant_id"))
            role = await _privileged_role(stored["group_id"], scope)
            if role is not None:
                await checker.set_global_role(int(parent_pk), role, False)
            else:
                await checker.revoke_role(
                    int(parent_pk), int(stored["group_id"]), tenant=scope
                )

        async def add_user_permission(request, parent_pk, values):
            _require_superuser(request, "grant a permission")
            permission_id = values.get("permission_id")
            if permission_id in (None, ""):
                return
            perm = await _permission_row(permission_id)
            await _checker(request).grant_user_perm(
                int(parent_pk), perm.codename, perm.model_name
            )

        async def remove_user_permission(request, parent_pk, stored):
            _require_superuser(request, "revoke a permission")
            perm = await _permission_row(stored["permission_id"])
            checker = _checker(request)
            scope = TenantKey.stored(stored.get("tenant_kind"), stored.get("tenant_id"))
            if scope is None:
                await checker.revoke_user_perm(
                    int(parent_pk), perm.codename, perm.model_name
                )
            else:
                await checker.revoke_tenant_perm(
                    int(parent_pk), perm.codename, perm.model_name, scope
                )

        # ── Bulk actions ────────────────────────────────────────────────
        async def _bulk_add_to_group(request, group_name, selected_ids):
            """Grant a GLOBAL role to the selected users.

            The admin's group actions ("add to staff", "add to superuser") are
            site-wide, so both the group and the memberships are resolved in the
            global scope: an organization-scoped membership of the same group
            does not count as already-a-member, and the rows written are global.
            The grants run through set_global_role_many — the batched form of
            the one writer the user form uses — so the role, its derived
            column, the audit trail and live-session invalidation all move
            together, in a fixed number of statements however many users are
            selected.
            """
            checker = _checker(request)
            grp = await checker.get_group_by_name(group_name)
            if grp is None:
                return f"No '{group_name}' group found. Run 'hyper setup' first."

            uids = [int(u) for u in selected_ids if u]
            if not uids:
                return f"Added 0 user(s) to {group_name} group."
            added = await checker.set_global_role_many(uids, group_name, True)
            return f"Added {len(added)} user(s) to {group_name} group."

        async def add_to_staff_group(config, request, selected_ids):
            # Privilege-granting bulk action: gated on change_users by the
            # action handler, and on the actor being a superuser here, as the
            # form's privilege flags are.
            if not _acting_superuser(request):
                return "Only superusers can grant staff access."
            return await _bulk_add_to_group(request, "staff", selected_ids)

        async def add_to_superuser_group(config, request, selected_ids):
            if not _acting_superuser(request):
                return "Only superusers can grant superuser access."
            return await _bulk_add_to_group(request, "superuser", selected_ids)

        async def deactivate_users(config, request, selected_ids):
            ids = [int(i) for i in selected_ids]
            if not _acting_superuser(request):
                protected = await (
                    User.objects.using(self._get_db())
                    .filter(id__in=ids, is_superuser=True)
                    .count()
                )
                if protected:
                    return "Only superusers can deactivate a superuser."
            # The checker writes the flag, audits each user and raises their
            # epochs, so a deactivated user's live session ends on its next
            # request rather than at expiry.
            changed = await _checker(request).set_active_many(ids, False)
            return f"Deactivated {len(changed)} user(s)."

        self.register(
            User,
            slug="users",
            list_display=["username", "email", "is_staff", "is_superuser", "is_active"],
            search_fields=["username", "email", "first_name", "last_name"],
            list_filter=["is_staff", "is_superuser", "is_active"],
            fieldsets=[
                Fieldset(
                    title="Account", fields=["username", "email", _NEW_PASSWORD_FIELD]
                ),
                Fieldset(title="Personal", fields=["first_name", "last_name"]),
                Fieldset(
                    title="Permissions",
                    fields=["is_active", "is_staff", "is_superuser"],
                ),
            ],
            exclude_fields=["password_hash", "last_login", "created_at"],
            readonly_fields=["last_login", "created_at"],
            save_hooks=[hash_password_hook, escalation_guard],
            ordering="-id",
            inlines=[
                InlineConfig(
                    model_class=UserGroup,
                    fields=["group_id"],
                    writer=InlineWriter(add=add_user_role, delete=remove_user_role),
                ),
                InlineConfig(
                    model_class=UserPermission,
                    fields=["permission_id"],
                    writer=InlineWriter(
                        add=add_user_permission, delete=remove_user_permission
                    ),
                ),
                *extra_user_inlines,
            ],
            actions=_application_user_actions(
                [
                    Action("add_to_staff", "Add to staff group", add_to_staff_group),
                    Action(
                        "add_to_superuser",
                        "Add to superuser group",
                        add_to_superuser_group,
                    ),
                    Action(
                        "deactivate",
                        "Deactivate selected",
                        deactivate_users,
                        confirm=True,
                    ),
                ],
                user_actions,
            ),
            authority_writer=AuthorityWriter(
                change=change_user_row, columns=route_user_privileges
            ),
        )

        # Inject the _new_password virtual field into the User config
        user_config = self._models["users"]
        pw_field = AdminField(
            name=_NEW_PASSWORD_FIELD,
            label="Password",
            python_type=str,
            widget="password",
            required=False,
            default=None,
            attrs={
                "placeholder": "Leave blank to keep current",
                "autocomplete": "new-password",
            },
            choices=None,
            is_pk=False,
            is_auto=False,
            is_readonly=False,
            foreign_key=None,
        )
        user_config.fields.append(pw_field)

        # ── Group/Role management (hierarchical RBAC) ────────────────────
        # The privileged roles are read by NAME (a member of "superuser" is a
        # superuser), so a rename into or out of one is a grant or a revoke of
        # that privilege to every holder, and the form refuses it outright.
        privileged_names = frozenset(_GLOBAL_ROLE_BY_COLUMN.values())

        def _refuse_group_name(request, name: str, current: str | None) -> None:
            if name == current:
                return
            if name in privileged_names or (current in privileged_names):
                raise AdminWriteRefused(
                    f"The {current if current in privileged_names else name!r} "
                    f"role is read by name; it cannot be renamed, and no group "
                    f"can be renamed into it.",
                    status=403,
                )
            if name.startswith(ORG_ROLE_GROUP_PREFIX):
                raise AdminWriteRefused(
                    f"{ORG_ROLE_GROUP_PREFIX!r} names organization roles, which "
                    f"the organization layer creates.",
                    status=403,
                )
            if current is not None:
                _require_superuser(request, "rename a group")

        def _refuse_kind_change(values, stored) -> None:
            for column in ("org_rank", "tenant_kind", "tenant_id"):
                if column in values and values[column] != stored.get(column):
                    raise AdminWriteRefused(
                        f"A group's {column} is fixed when it is created; the "
                        f"admin cannot change it.",
                        status=403,
                    )

        async def add_group(request, values):
            name = str(values.get("name") or "")
            _refuse_group_name(request, name, None)
            parent_id = values.get("parent_id")
            if parent_id is not None:
                _require_superuser(request, "place a group under a parent")
            group = await _checker(request).create_group(
                name,
                parent_id=parent_id,
                priority=(
                    DEFAULT_GROUP_PRIORITY
                    if values.get("priority") is None
                    else int(values["priority"])
                ),
            )
            return group.id

        async def change_group(request, pk, values, stored):
            _refuse_kind_change(values, stored)
            name = str(values.get("name") or stored["name"])
            _refuse_group_name(request, name, stored["name"])
            checker = _checker(request)
            parent_id = values.get("parent_id", stored.get("parent_id"))
            if parent_id != stored.get("parent_id"):
                _require_superuser(request, "re-parent a group")
                await checker.set_group_parent(int(pk), parent_id)
            given = values.get("priority")
            priority = int(stored["priority"] if given is None else given)
            tier = str(
                values.get("rate_limit_tier", stored.get("rate_limit_tier")) or ""
            )
            # A save that moved nothing is not a policy change.
            if (name, priority, tier) != (
                stored["name"],
                stored.get("priority"),
                stored.get("rate_limit_tier"),
            ):
                await checker.update_group(
                    int(pk), name=name, priority=priority, rate_limit_tier=tier
                )

        async def delete_group(request, pk, stored):
            if stored["name"] in privileged_names:
                raise AdminWriteRefused(
                    f"The {stored['name']!r} role cannot be deleted.", status=403
                )
            _require_superuser(request, "delete a group")
            await _checker(request).delete_group(int(pk))

        async def add_group_permission(request, parent_pk, values):
            _require_superuser(request, "grant a permission to a group")
            permission_id = values.get("permission_id")
            if permission_id in (None, ""):
                return
            perm = await _permission_row(permission_id)
            await _checker(request).grant_group_perm(
                int(parent_pk), perm.codename, perm.model_name
            )

        async def remove_group_permission(request, parent_pk, stored):
            _require_superuser(request, "revoke a group's permission")
            perm = await _permission_row(stored["permission_id"])
            await _checker(request).revoke_group_perm(
                int(parent_pk), perm.codename, perm.model_name
            )

        self.register(
            Group,
            slug="groups",
            list_display=["name", "parent_id", "priority"],
            search_fields=["name"],
            fieldsets=[
                Fieldset(title="Group", fields=["name"]),
                Fieldset(title="Hierarchy", fields=["parent_id", "priority"]),
            ],
            # The kind and scope of a group are fixed at creation.
            readonly_fields=["tenant_kind", "tenant_id", "org_rank"],
            inlines=[
                InlineConfig(
                    model_class=GroupPermission,
                    fields=["permission_id"],
                    writer=InlineWriter(
                        add=add_group_permission, delete=remove_group_permission
                    ),
                )
            ],
            authority_writer=AuthorityWriter(
                add=add_group, change=change_group, delete=delete_group
            ),
        )

        # ── Permission management ────────────────────────────────────────
        # A permission's codename and model are what every grant of it
        # confers, so the rows are written by the checker's verbs: renaming
        # or deleting one raises the policy generation in the same
        # transaction, and only a superuser may do either.

        async def add_permission(request, values):
            _require_superuser(request, "define a permission")
            try:
                perm = await _checker(request).create_permission(
                    str(values.get("codename") or ""),
                    str(values.get("model_name") or ""),
                    str(values.get("name") or ""),
                )
            except ValueError as exc:
                raise AdminWriteRefused(str(exc), status=400) from exc
            return perm.id

        async def change_permission(request, pk, values, stored):
            _require_superuser(request, "change a permission")
            try:
                await _checker(request).update_permission(
                    int(pk),
                    codename=str(values.get("codename", stored["codename"]) or ""),
                    model_name=str(
                        values.get("model_name", stored["model_name"]) or ""
                    ),
                    name=str(values.get("name", stored["name"]) or ""),
                )
            except ValueError as exc:
                raise AdminWriteRefused(str(exc), status=400) from exc

        async def delete_permission(request, pk, stored):
            _require_superuser(request, "delete a permission")
            await _checker(request).delete_permission(int(pk))

        self.register(
            Permission,
            slug="permissions",
            list_display=["codename", "name", "model_name"],
            search_fields=["codename", "name", "model_name"],
            list_filter=["model_name"],
            ordering="model_name",
            authority_writer=AuthorityWriter(
                add=add_permission,
                change=change_permission,
                delete=delete_permission,
            ),
        )

        # ── Object-level permissions ────────────────────────────────────
        self.register(
            AuthObjectPermission,
            slug="object-permissions",
            list_display=[
                "permission_id",
                "object_model",
                "object_id",
                "user_id",
                "group_id",
            ],
            search_fields=["object_model", "object_id"],
            list_filter=["object_model"],
            fieldsets=[
                Fieldset(title="Target", fields=["object_model", "object_id"]),
                Fieldset(title="Permission", fields=["permission_id"]),
                Fieldset(title="Grant To", fields=["user_id", "group_id"]),
            ],
        )

        # ── Conditional rules ───────────────────────────────────────────
        # Save hook: assemble structured _rc_* fields into rule_config JSON
        async def rule_config_hook(values, is_edit):
            rule_type = values.get("rule_type", "")
            config = {}
            if rule_type == "is_owner":
                config["owner_field"] = (
                    values.pop("_rc_owner_field", "user_id") or "user_id"
                )
            elif rule_type == "time_window":
                config["start"] = values.pop("_rc_start", "09:00") or "09:00"
                config["end"] = values.pop("_rc_end", "17:00") or "17:00"
                config["timezone"] = values.pop("_rc_timezone", "UTC") or "UTC"
            elif rule_type == "ip_range":
                raw = values.pop("_rc_ranges", "") or ""
                config["ranges"] = [r.strip() for r in raw.split("\n") if r.strip()]
            elif rule_type == "field_match":
                config["field"] = values.pop("_rc_field", "") or ""
                raw = values.pop("_rc_values", "") or ""
                config["values"] = [v.strip() for v in raw.split("\n") if v.strip()]
            elif rule_type == "custom":
                config["module"] = values.pop("_rc_module", "") or ""
                config["function"] = values.pop("_rc_function", "") or ""
            # Clean up any remaining _rc_ fields
            for k in list(values):
                if k.startswith("_rc_"):
                    values.pop(k)
            # Only overwrite rule_config if structured fields were provided
            if config:
                values["rule_config"] = rule_config_to_json(
                    parse_rule_config(rule_type, config)
                )
            return values

        self.register(
            AuthPermissionRule,
            slug="permission-rules",
            list_display=[
                "rule_type",
                "permission_id",
                "is_deny",
                "priority",
                "group_id",
                "user_id",
            ],
            search_fields=["rule_type"],
            list_filter=["rule_type", "is_deny"],
            fieldsets=[
                Fieldset(title="Rule", fields=["permission_id", "rule_type"]),
                Fieldset(
                    title="Rule Configuration",
                    fields=[
                        "_rc_owner_field",
                        "_rc_start",
                        "_rc_end",
                        "_rc_timezone",
                        "_rc_ranges",
                        "_rc_field",
                        "_rc_values",
                        "_rc_module",
                        "_rc_function",
                    ],
                ),
                Fieldset(title="Scope", fields=["group_id", "user_id"]),
                Fieldset(title="Behavior", fields=["priority", "is_deny"]),
            ],
            exclude_fields=["rule_config"],
            save_hooks=[rule_config_hook],
        )

        # Inject virtual fields for rule configuration
        rule_cfg = self._models["permission-rules"]
        virtual_fields = [
            AdminField(
                name="_rc_owner_field",
                label="Owner Field",
                python_type=str,
                widget="text",
                required=False,
                default="user_id",
                attrs={"placeholder": "e.g. user_id, author_id"},
                choices=None,
                is_pk=False,
                is_auto=False,
                is_readonly=False,
                foreign_key=None,
            ),
            AdminField(
                name="_rc_start",
                label="Start Time",
                python_type=str,
                widget="text",
                required=False,
                default="09:00",
                attrs={"placeholder": "HH:MM"},
                choices=None,
                is_pk=False,
                is_auto=False,
                is_readonly=False,
                foreign_key=None,
            ),
            AdminField(
                name="_rc_end",
                label="End Time",
                python_type=str,
                widget="text",
                required=False,
                default="17:00",
                attrs={"placeholder": "HH:MM"},
                choices=None,
                is_pk=False,
                is_auto=False,
                is_readonly=False,
                foreign_key=None,
            ),
            AdminField(
                name="_rc_timezone",
                label="Timezone",
                python_type=str,
                widget="text",
                required=False,
                default="UTC",
                attrs={"placeholder": "e.g. UTC, America/New_York"},
                choices=None,
                is_pk=False,
                is_auto=False,
                is_readonly=False,
                foreign_key=None,
            ),
            AdminField(
                name="_rc_ranges",
                label="IP Ranges (one CIDR per line)",
                python_type=str,
                widget="textarea",
                required=False,
                default="",
                attrs={"rows": "3", "placeholder": "10.0.0.0/8\n192.168.0.0/16"},
                choices=None,
                is_pk=False,
                is_auto=False,
                is_readonly=False,
                foreign_key=None,
            ),
            AdminField(
                name="_rc_field",
                label="Match Field",
                python_type=str,
                widget="text",
                required=False,
                default="",
                attrs={"placeholder": "e.g. status"},
                choices=None,
                is_pk=False,
                is_auto=False,
                is_readonly=False,
                foreign_key=None,
            ),
            AdminField(
                name="_rc_values",
                label="Allowed Values (one per line)",
                python_type=str,
                widget="textarea",
                required=False,
                default="",
                attrs={"rows": "3", "placeholder": "draft\nreview"},
                choices=None,
                is_pk=False,
                is_auto=False,
                is_readonly=False,
                foreign_key=None,
            ),
            AdminField(
                name="_rc_module",
                label="Module Path",
                python_type=str,
                widget="text",
                required=False,
                default="",
                attrs={"placeholder": "e.g. myapp.rules"},
                choices=None,
                is_pk=False,
                is_auto=False,
                is_readonly=False,
                foreign_key=None,
            ),
            AdminField(
                name="_rc_function",
                label="Function Name",
                python_type=str,
                widget="text",
                required=False,
                default="",
                attrs={"placeholder": "e.g. check_budget_limit"},
                choices=None,
                is_pk=False,
                is_auto=False,
                is_readonly=False,
                foreign_key=None,
            ),
        ]
        for vf in virtual_fields:
            rule_cfg.fields.append(vf)

        # ── Field-level permissions ─────────────────────────────────────
        self.register(
            AuthFieldPermission,
            slug="field-permissions",
            list_display=["model_name", "field_name", "access", "group_id", "user_id"],
            search_fields=["model_name", "field_name"],
            list_filter=["model_name", "access"],
            fieldsets=[
                Fieldset(title="Field", fields=["model_name", "field_name"]),
                Fieldset(title="Access", fields=["access"]),
                Fieldset(title="Grant To", fields=["group_id", "user_id"]),
            ],
        )

        # ── Post-registration field overrides (choices for select widgets) ──
        # PermissionRule: rule_type → the registered rule types (an open
        # registry, not an enum; the writer refuses a type nobody registered).
        # FieldPermission.access is the FieldAccess enum the column is
        # annotated with, so its select is derived at registration.
        rule_cfg = self._models["permission-rules"]
        for f in rule_cfg.fields:
            if f.name == "rule_type":
                f.choices = [
                    (name, name.replace("_", " ").title())
                    for name in registered_rule_types()
                ]
                f.widget = "select"

        # ── RBAC management views (routes) ────────────────────────────────
        p = self.prefix
        aw = self._auth_wrap

        # Effective permissions: GET /admin/users/{id}/effective-permissions/
        self.app.router.add(
            "GET",
            f"{p}/users/{{id}}/effective-permissions/",
            aw(self._make_effective_perms_view()),
        )

        # Permission decision checker: GET/POST /admin/permission-check/
        self.app.router.add(
            "GET", f"{p}/permission-check/", aw(self._make_perm_check_view())
        )
        self.app.router.add(
            "POST", f"{p}/permission-check/", aw(self._make_perm_check_handler())
        )

        # Group hierarchy tree: GET /admin/groups/tree/
        self.app.router.add(
            "GET", f"{p}/groups/tree/", aw(self._make_group_tree_view())
        )

        # RBAC audit log: GET /admin/rbac-audit/
        self.app.router.add("GET", f"{p}/rbac-audit/", aw(self._make_rbac_audit_view()))

        # RBAC policy export/import: GET /admin/rbac-policy/
        # The policy is every grant there is: reading it whole, and above all
        # replacing it, is a superuser's act, and the import is a state-changing
        # POST that carries the admin's CSRF token like every other.
        self.app.router.add(
            "GET",
            f"{p}/rbac-policy/",
            self._auth_wrap_superuser(self._make_rbac_policy_view(), mutating=False),
        )
        self.app.router.add(
            "GET",
            f"{p}/rbac-export/download/",
            self._auth_wrap_superuser(self._make_rbac_export_handler(), mutating=False),
        )
        self.app.router.add(
            "POST",
            f"{p}/rbac-import/",
            self._auth_wrap_superuser(self._make_rbac_import_handler(), mutating=True),
        )

        # RBAC dashboard: GET /admin/rbac-dashboard/
        self.app.router.add(
            "GET", f"{p}/rbac-dashboard/", aw(self._make_rbac_dashboard_view())
        )

        # The activity trail: every authorization change, every admin
        # add/change/delete and every event an application records. Read-only
        # (its one writer is hyperdjango.audit.record_activity).
        self.register(
            ActivityEvent,
            slug="activity",
            list_display=[
                "id",
                "verb",
                "target_type",
                "target_id",
                "actor_username",
                "via",
                "created_at",
            ],
            search_fields=["verb", "actor_username", "target_type", "target_id"],
            list_filter=["verb", "target_type", "via"],
            readonly_fields=[
                "tenant_kind",
                "tenant_id",
                "actor_id",
                "actor_username",
                "via",
                "actor_role",
                "verb",
                "target_type",
                "target_id",
                "outcome",
                "detail",
                "request_id",
                "client_ip",
                "created_at",
                "updated_at",
            ],
            ordering="-id",
        )

        self._has_auth_models = True
        return self

    def register_ratelimit_models(self):
        """Register RateLimitRule for admin CRUD management.

        Provides a UI for managing per-path, per-method, per-tier rate limit rules.
        """
        self.register(
            RateLimitRule,
            slug="rate-limit-rules",
            list_display=[
                "name",
                "path_pattern",
                "method",
                "tier",
                "max_requests",
                "window_seconds",
                "cost",
                "priority",
                "is_active",
            ],
            search_fields=["name", "path_pattern"],
            list_filter=["method", "tier", "is_active"],
            ordering="priority",
            fieldsets=[
                Fieldset(title="Rule", fields=["name", "is_active"]),
                Fieldset(title="Matching", fields=["path_pattern", "method", "tier"]),
                Fieldset(
                    title="Limits", fields=["max_requests", "window_seconds", "cost"]
                ),
                Fieldset(title="Priority", fields=["priority"]),
            ],
        )

        # The method select is the RuleMethod enum the column is annotated
        # with (derived at registration); is_active reads as a select.
        rule_cfg = self._models.get("rate-limit-rules") or self._models.get(
            "ratelimitrule"
        )
        if rule_cfg:
            for f in rule_cfg.fields:
                if f.name == "is_active":
                    f.choices = [("true", "Active"), ("false", "Inactive")]
                    f.widget = "select"

        return self

    def register_cache_dashboard(self):
        """Register cache monitoring dashboard at /admin/cache/.

        Displays real-time stats from QueryCacheManager, LocMemCache,
        and TwoTierCache (if configured). Auto-refreshes every 5 seconds.
        """
        p = self.prefix
        aw = self._auth_wrap

        self.app.router.add("GET", f"{p}/cache/", aw(self._make_cache_view()))
        self.app.router.add("GET", f"{p}/cache/json", aw(self._make_cache_json()))

        self._has_cache_dashboard = True
        return self

    def _collect_cache_stats(self) -> dict[str, dict[str, int | float | list | str]]:
        """Gather stats from all cache subsystems."""
        stats: dict[str, dict[str, int | float | list | str]] = {}

        # Query cache
        qc = get_query_cache()
        qc_stats = qc.stats
        table_versions = qc.get_table_versions()
        total = qc_stats.hits + qc_stats.misses
        hit_rate = qc_stats.hits / total if total else 0.0
        stats["query_cache"] = {
            "hits": qc_stats.hits,
            "misses": qc_stats.misses,
            "total_requests": total,
            "hit_rate": f"{hit_rate:.1%}",
            "hit_rate_float": hit_rate,
            "invalidations": qc_stats.invalidations,
            "table_invalidations": qc_stats.table_invalidations,
            "row_invalidations": qc_stats.row_invalidations,
            "sets": qc_stats.sets,
            "table_count": len(table_versions),
        }
        stats["table_versions"] = [
            {"name": name, "version": ver}
            for name, ver in sorted(table_versions.items())
        ]

        # General cache
        cache = get_cache()
        if isinstance(cache, LocMemCache):
            entry_count = cache.count()
            stats["locmem"] = {
                "entry_count": entry_count,
                "max_size": cache.max_size,
                "utilization": f"{entry_count / cache.max_size:.1%}"
                if cache.max_size
                else "0%",
            }

        # TwoTierCache
        if isinstance(cache, TwoTierCache):
            two_tier = cache.get_stats()
            two_tier["l1_hit_rate_pct"] = int(two_tier["l1_hit_rate"] * 100)
            two_tier["l2_hit_rate_pct"] = int(two_tier["l2_hit_rate"] * 100)
            two_tier["overall_hit_rate_pct"] = int(two_tier["overall_hit_rate"] * 100)
            stats["two_tier"] = two_tier

        return stats

    def _make_cache_view(self):
        """Build the cache dashboard HTML view."""
        admin = self

        async def view(request):
            stats = admin._collect_cache_stats()
            ctx = admin._base_context(request)
            ctx["title"] = "Cache Dashboard"
            ctx["stats"] = stats
            html = admin._render(TEMPLATE_CACHE_DASHBOARD, ctx, request=request)
            return Response.html(html)

        return view

    def _make_cache_json(self):
        """Build the cache dashboard JSON API endpoint."""
        admin = self

        async def view(request):
            stats = admin._collect_cache_stats()
            return Response.json(stats)

        return view

    # ── RBAC UI views ──────────────────────────────────────────────────

    def _make_effective_perms_view(self):
        """Build the effective permissions view for a user."""
        admin = self

        async def view(request, id: int):
            db = admin._get_db()
            checker = PermissionChecker(db)
            data = await checker.explain_effective_permissions(id)

            if data.get("user") is None:
                # error-contract: HTML admin surface — a browser panel, not an API
                return Response.html("<h1>User not found</h1>", status=404)

            user = data["user"]
            ctx = admin._base_context(request)
            ctx["title"] = f"Effective Permissions — {user.get('username', 'Unknown')}"
            ctx["user_info"] = user
            ctx["groups"] = data["groups"]
            ctx["direct_perms"] = data["direct_permissions"]
            ctx["inherited_perms"] = data["inherited_permissions"]
            ctx["object_perms"] = data["object_permissions"]
            ctx["rules"] = data["rules"]
            ctx["field_access"] = data["field_access"]
            ctx["back_url"] = f"{admin.prefix}/users/{id}/"

            html = admin._render(TEMPLATE_EFFECTIVE_PERMS, ctx, request=request)
            return Response.html(html)

        return view

    def _make_perm_check_view(self):
        """Build the permission checker form view."""
        admin = self

        async def view(request):
            ctx = admin._base_context(request)
            ctx["title"] = "Permission Checker"
            ctx["result"] = None
            ctx["models"] = list(admin._models.keys())
            html = admin._render(TEMPLATE_PERM_CHECK, ctx, request=request)
            return Response.html(html)

        return view

    def _make_perm_check_handler(self):
        """Handle permission check form submission."""
        admin = self

        async def handler(request):
            # `Request` has no `_form_data` — the parsed body is what `form()`
            # returns, one LIST per field name, which the admin collapses to one
            # value per name the way every other submission here is collapsed.
            # Reading the attribute that does not exist made every POST to the
            # permission checker an AttributeError.
            form = _form_scalars(await request.form())

            # A bare int() answered a non-numeric user_id with a 500 and a
            # million-digit one by converting it. Zero stays the form's own
            # "nobody selected" value.
            user_id = bounded_row_id(
                form.get("user_id", "0"),
                name="user_id",
                hi=_USER_ID_MAX,
                lo=0,
            )
            perm = form.get("perm", "")
            model_name = form.get("model_name", "")

            db = admin._get_db()
            checker = PermissionChecker(db)
            user_dict = await checker.get_user_by_id(user_id)

            result = None
            if user_dict:

                class UserProxy:
                    pass

                u = UserProxy()
                for k, v in user_dict.items():
                    # dynamic-attr: project a runtime DB row dict onto a UserProxy so the checker can read .id/.is_active etc. off it
                    setattr(u, k, v)
                result = await checker.explain_permission_decision(u, perm, model_name)
                result["username"] = user_dict.get("username", "")

            ctx = admin._base_context(request)
            ctx["title"] = "Permission Checker"
            ctx["result"] = result
            ctx["models"] = list(admin._models.keys())
            ctx["form_user_id"] = user_id
            ctx["form_perm"] = perm
            ctx["form_model"] = model_name
            html = admin._render(TEMPLATE_PERM_CHECK, ctx, request=request)
            return Response.html(html)

        return handler

    def _make_group_tree_view(self):
        """Build the group hierarchy tree view."""
        admin = self

        async def view(request):
            db = admin._get_db()
            # Load all groups with permission counts
            rows = await db.query(
                "SELECT g.id, g.name, g.parent_id, g.priority, "
                "COALESCE(pc.cnt, 0) AS perm_count, "
                "COALESCE(mc.cnt, 0) AS member_count "
                "FROM hyper_groups g "
                "LEFT JOIN (SELECT group_id, COUNT(*) AS cnt FROM hyper_group_permissions GROUP BY group_id) pc ON pc.group_id = g.id "
                "LEFT JOIN (SELECT group_id, COUNT(*) AS cnt FROM hyper_user_groups GROUP BY group_id) mc ON mc.group_id = g.id "
                "ORDER BY g.priority ASC, g.name"
            )
            cols = ["id", "name", "parent_id", "priority", "perm_count", "member_count"]
            groups = [
                dict(zip(cols, r)) if not isinstance(r, dict) else r for r in rows
            ]

            # Build tree structure
            by_id = {g["id"]: {**g, "children": []} for g in groups}
            roots = []
            for g in groups:
                node = by_id[g["id"]]
                parent = g["parent_id"]
                if parent and parent in by_id:
                    by_id[parent]["children"].append(node)
                else:
                    roots.append(node)

            # Flatten with depth for rendering
            flat = []

            def walk(node, depth):
                flat.append({**node, "depth": depth})
                for child in node["children"]:
                    walk(child, depth + 1)

            for root in roots:
                walk(root, 0)

            ctx = admin._base_context(request)
            ctx["title"] = "Group Hierarchy"
            ctx["tree"] = flat
            html = admin._render(TEMPLATE_GROUP_TREE, ctx, request=request)
            return Response.html(html)

        return view

    def _make_rbac_audit_view(self):
        """Build the activity log view: the newest events of the one trail
        (authorization changes among them), visible from here."""
        admin = self

        async def view(request):
            db = admin._get_db()
            entries = await _recent_activity(db, _ACTIVITY_PAGE)

            ctx = admin._base_context(request)
            ctx["title"] = "Activity Log"
            ctx["entries"] = entries
            html = admin._render(TEMPLATE_RBAC_AUDIT, ctx, request=request)
            return Response.html(html)

        return view

    def _make_rbac_policy_view(self):
        """Build the RBAC policy export/import page."""
        admin = self

        async def view(request):
            db = admin._get_db()
            checker = PermissionChecker(db)

            # Quick stats for the export panel
            stats = {}
            for table, key in [
                ("hyper_groups", "groups"),
                ("hyper_permissions", "permissions"),
                ("hyper_permission_rules", "rules"),
                ("hyper_field_permissions", "field_permissions"),
            ]:
                row = await db.query_one(f"SELECT COUNT(*) FROM {table}")
                stats[key] = (
                    int(row[0] if not isinstance(row, dict) else row["count"])
                    if row
                    else 0
                )

            ctx = admin._base_context(request)
            ctx["title"] = "RBAC Policy Export/Import"
            ctx["export_stats"] = stats
            ctx["import_result"] = None
            html = admin._render(TEMPLATE_RBAC_EXPORT, ctx, request=request)
            return Response.html(html)

        return view

    def _make_rbac_export_handler(self):
        """Build the RBAC policy JSON download handler."""
        admin = self

        async def view(request):
            db = admin._get_db()
            checker = PermissionChecker(db)
            policy = await checker.export_policy()
            resp = Response.json(policy)
            resp.headers["content-disposition"] = content_disposition_attachment(
                "rbac-policy.json"
            )
            return resp

        return view

    def _make_rbac_import_handler(self):
        """Build the RBAC policy import handler (POST, multipart form)."""
        admin = self

        async def view(request):
            db = admin._get_db()
            # The import is attributed to the superuser who ran it; the
            # checker validates the whole document and writes it through its
            # own writers in one transaction, or writes nothing.
            checker = PermissionChecker(db, actor=acting_admin_actor(request))

            # The page's form is multipart: the policy is the uploaded
            # ``policy_file``, the replace switch a form field. Nothing else is
            # read as a policy — a bare body is not one.
            form = await request.form()
            uploads = await request.files()
            upload = uploads.get("policy_file")
            if upload is None:
                import_result = {
                    "imported": {},
                    "errors": ["No policy file was uploaded (policy_file)."],
                }
            else:
                try:
                    policy_data = fast_json_loads(upload.data.decode("utf-8"))
                except (ValueError, UnicodeDecodeError) as e:
                    import_result = {"imported": {}, "errors": [f"Invalid JSON: {e}"]}
                else:
                    if isinstance(policy_data, dict):
                        import_result = await checker.import_policy(
                            policy_data,
                            clear_existing=_form_first(form, "clear_existing") == "1",
                        )
                    else:
                        import_result = {
                            "imported": {},
                            "errors": ["A policy document is a JSON object."],
                        }

            # Re-render the policy page with results
            stats = {}
            for table, key in [
                ("hyper_groups", "groups"),
                ("hyper_permissions", "permissions"),
                ("hyper_permission_rules", "rules"),
                ("hyper_field_permissions", "field_permissions"),
            ]:
                row = await db.query_one(f"SELECT COUNT(*) FROM {table}")
                stats[key] = (
                    int(row[0] if not isinstance(row, dict) else row["count"])
                    if row
                    else 0
                )

            ctx = admin._base_context(request)
            ctx["title"] = "RBAC Policy Export/Import"
            ctx["export_stats"] = stats
            ctx["import_result"] = import_result
            html = admin._render(TEMPLATE_RBAC_EXPORT, ctx, request=request)
            return Response.html(html)

        return view

    def _make_rbac_dashboard_view(self):
        """Build the RBAC overview dashboard with stats and charts."""
        admin = self

        async def view(request):
            db = admin._get_db()
            stats = {}

            # Totals
            for table, key in [
                ("hyper_groups", "total_groups"),
                ("hyper_permissions", "total_permissions"),
                ("hyper_permission_rules", "total_rules"),
            ]:
                row = await db.query_one(f"SELECT COUNT(*) FROM {table}")
                stats[key] = (
                    int(row[0] if not isinstance(row, dict) else row["count"])
                    if row
                    else 0
                )

            row = await db.query_one(
                "SELECT COUNT(*) FROM hyper_users WHERE is_active = true"
            )
            stats["total_users"] = (
                int(row[0] if not isinstance(row, dict) else row["count"]) if row else 0
            )

            # Users per group
            rows = await db.query(
                "SELECT g.name, COUNT(ug.user_id) AS cnt "
                "FROM hyper_groups g "
                "LEFT JOIN hyper_user_groups ug ON g.id = ug.group_id "
                "GROUP BY g.id, g.name ORDER BY cnt DESC"
            )
            users_per_group = []
            max_count = 1
            for r in rows:
                if isinstance(r, dict):
                    d = {"name": r["name"], "count": int(r["cnt"]) if r["cnt"] else 0}
                else:
                    d = {"name": r[0], "count": int(r[1]) if r[1] else 0}
                max_count = max(max_count, d["count"])
                users_per_group.append(d)
            for d in users_per_group:
                d["pct"] = int(d["count"] / max_count * 100) if max_count > 0 else 0
            stats["users_per_group"] = users_per_group

            # Permission coverage by model
            rows = await db.query(
                "SELECT p.model_name, "
                "COUNT(DISTINCT p.id) AS perm_count, "
                "COUNT(DISTINCT gp.group_id) AS group_count, "
                "COUNT(DISTINCT up.user_id) AS user_count "
                "FROM hyper_permissions p "
                "LEFT JOIN hyper_group_permissions gp ON p.id = gp.permission_id "
                "LEFT JOIN hyper_user_permissions up ON p.id = up.permission_id "
                "GROUP BY p.model_name ORDER BY p.model_name"
            )
            coverage = []
            for r in rows:
                d = (
                    dict(
                        zip(
                            ["model_name", "perm_count", "group_count", "user_count"], r
                        )
                    )
                    if not isinstance(r, dict)
                    else r
                )
                for k in _COVERAGE_COUNT_KEYS:
                    d[k] = int(d[k]) if d[k] else 0
                coverage.append(d)
            stats["permission_coverage"] = coverage

            # Orphaned permissions (not assigned to any user or group)
            rows = await db.query(
                "SELECT p.codename, p.model_name FROM hyper_permissions p "
                "WHERE p.id NOT IN (SELECT permission_id FROM hyper_group_permissions) "
                "AND p.id NOT IN (SELECT permission_id FROM hyper_user_permissions) "
                "ORDER BY p.model_name, p.codename"
            )
            orphaned = []
            for r in rows:
                d = (
                    dict(zip(["codename", "model_name"], r))
                    if not isinstance(r, dict)
                    else r
                )
                orphaned.append(d)
            stats["orphaned_permissions"] = orphaned

            # Recent activity (authorization changes among it)
            stats["recent_changes"] = await _recent_activity(db)

            ctx = admin._base_context(request)
            ctx["title"] = "RBAC Overview"
            ctx["stats"] = stats
            html = admin._render(TEMPLATE_RBAC_DASHBOARD, ctx, request=request)
            return Response.html(html)

        return view

    async def _builtin_delete_action(self, config, request, selected_ids):
        """Built-in bulk delete action.

        Each row is read in this admin's scope first — a selected id outside
        it is skipped, never deleted — and a model written through its
        ``Meta.write_authority`` is deleted by that authority's verb. The
        selection is one transaction: every row goes, each with the audit
        line the single delete writes, or — when the authority refuses one —
        none does. The post-delete hook runs for each row once it has
        committed, as it does after the single delete.
        """
        writer = config.authority_writer
        deleted: list[int] = []
        db = self._get_db()
        try:
            async with db.transaction():
                for pk in selected_ids:
                    row_pk = int(pk)
                    delete_obj = await self._get_row(config, row_pk, request=request)
                    if delete_obj is None:
                        continue
                    for hook in config.delete_hooks:
                        if _hook_param_count(hook) >= 3:
                            await hook(request, row_pk, delete_obj)
                        else:
                            await hook(row_pk)
                    if writer is not None and writer.delete is not None:
                        await writer.delete(request, row_pk, delete_obj)
                    else:
                        await self._delete_row(config, row_pk, request=request)
                    await self._audit_log(
                        "delete", config, row_pk, str(row_pk), request=request
                    )
                    deleted.append(row_pk)
        except _FORM_REFUSALS as exc:
            return f"Refused: {_refusal_message(exc)}; nothing was deleted"
        if config.on_delete is not None:
            for row_pk in deleted:
                await config.on_delete(request, row_pk)
        return f"Deleted {len(deleted)} {config.name}(s)"

    def _base_context(self, request):
        """Common template context for a page rendered for ``request``.

        The request is required: every page carries the form token its writes
        are checked against (``csrf_input``) and the request's CSP nonce. When
        it was optional, the full pages — the add and change forms, the
        dashboard, the history and RBAC views — were rendered without it, so a
        browser saving a form posted no token and the panel's own check
        refused the write."""
        ctx = {
            "admin_title": self.title,
            "prefix": self.prefix,
            "registered_models": [
                {"slug": cfg.slug, "name": cfg.name} for cfg in self._models.values()
            ],
            "nav_links": [
                {"label": link.label, "url": link.url} for link in self._nav_links
            ],
        }
        ctx["csrf_token"] = self._generate_csrf_token(request)
        ctx["csrf_input"] = (
            f'<input type="hidden" name="_csrf_token" value="{ctx["csrf_token"]}">'
        )
        # dynamic-attr: csp_nonce is an OPTIONAL, middleware-supplied request attribute (nonce-based CSP middleware), not a declared Request field; when present the admin renders a matching nonce="..." on inline <script>/<style>
        csp_nonce = getattr(request, "csp_nonce", None)
        if csp_nonce:
            ctx["csp_nonce"] = csp_nonce
        return ctx

    def _generate_csrf_token(self, request) -> str:
        """Generate CSRF token from admin session cookie via HMAC."""
        cookie = request.cookies.get(ADMIN_SESSION_COOKIE, "")
        return sign_data_with_key(f"csrf:{cookie}", self._signing_key)

    def _verify_csrf_token(self, request) -> bool:
        """Verify CSRF token from form data against session cookie.

        Checks form body (_form._csrf_token) first, then X-CSRF-Token header.
        Returns True if auth not required, or if token matches session HMAC.
        """
        if not self._require_auth:
            return True

        form_token: str | None = None
        form = request._form
        if form:
            form_token = _form_first(form, "_csrf_token")
        if not form_token:
            form_token = request.headers.get("x-csrf-token")
        if not form_token:
            return False
        expected = self._generate_csrf_token(request)
        return hmac.compare_digest(form_token, expected)

    async def _enforce_post_security(
        self, config, request, required_perm: str
    ) -> Response | None:
        """Check permission + CSRF for POST handlers. Returns error Response or None if OK.

        Centralizes the permission + CSRF check pattern used by all admin POST
        handlers (add, edit, delete, bulk action, save_list) to avoid duplication.
        """
        # Load user permissions from DB (lazy, cached per request)
        user = request._admin_user or self._check_auth(request)
        await self._load_user_permissions(user)

        perms = self._get_model_perms(config, request)
        if not perms.get(required_perm):
            return Response.error(403, f"Permission denied: {required_perm}")

        # Parse form body (needed for CSRF token extraction)
        await request.form()

        if not self._verify_csrf_token(request):
            return Response.error(403, "CSRF token invalid")

        return None  # All checks passed

    def _get_session_store(self):
        """Get or create the admin session store.

        SYNC-STORE-ONLY: the admin always uses the in-memory ``InMemorySessionStore``
        (never the async ``DatabaseSessionStore``). Every admin call site
        (``_check_auth``, ``_login_handler``, ``hash_password_hook``,
        ``_logout_handler``) therefore invokes ``store.get``/``create``/
        ``delete``/``invalidate_by_hash``/``invalidate_for_user`` synchronously
        without ``await``. That is correct for the in-memory store; wiring an
        async store here would require awaiting all of those sites.

        On first creation the store's ``invalidate_for_user`` is registered as a
        global session-invalidation hook, and as the kind that ENDS sessions,
        because that is what this one does: it deletes the user's rows. Hooks
        of that kind are called only by ``end_user_sessions`` — a logout
        everywhere, a password change, an operator revoking access — and never
        by an authorization change, which re-materializes the session instead.
        """
        if self._session_store is None:
            # max_age unset: SESSION_COOKIE_AGE_SECONDS, the one session lifetime
            # (it was a hard-coded day the setting did not reach).
            self._session_store = InMemorySessionStore()
            # ends_session: this hook DESTROYS the user's admin sessions, so it
            # belongs to the verb that means the credential is finished. It was
            # registered as a plain cache-drop, and a plain cache-drop is what
            # every authorization change fires: somebody else granting an
            # administrator a role signed that administrator out of the page
            # they were working in, because the only thing this store knows how
            # to do about a change is delete.
            register_session_invalidation_hook(
                self._session_store.invalidate_for_user, ends_session=True
            )
        return self._session_store

    def _check_auth(self, request):
        """Check if the current request is from an authenticated staff user.

        Returns the user dict if authenticated, None otherwise.
        Verifies the session auth hash if present — if the user's password
        has changed since login, the session is silently invalidated.
        """
        if not self._require_auth:
            return {"username": "anonymous", "is_staff": True, "is_superuser": True}

        cookie = request.cookies.get(ADMIN_SESSION_COOKIE)
        if not cookie:
            return None
        session_id = verify_signed_data_with_key(cookie, self._signing_key)
        if not session_id:
            return None
        store = self._get_session_store()
        data = store.get(session_id)
        if not data:
            return None
        if not data.get("is_staff"):
            return None

        # Whether the privileges frozen into this session are still the true
        # ones is decided by _refresh_stale_session, on the asynchronous gate
        # just above this: the answer to a stale stamp is to recompute the set
        # from the database, which is a read this synchronous path cannot make.

        # Verify session auth hash — detects password changes.
        # This is a lazy invalidation: we mark the session_id for async
        # verification in _check_auth_async. For sync _check_auth, we
        # store the session_id on the request for later async verification.
        request._admin_session_id = session_id
        return data

    async def _check_auth_with_hash_verify(self, request, user):
        """Verify session auth hash asynchronously (needs DB access).

        If the stored session auth hash doesn't match the user's current
        password_hash, the session is invalidated (password was changed).
        """
        stored_hash = user.get("_session_auth_hash", "")
        if not stored_hash:
            return True  # Session without a stored auth hash — allow through

        user_id = user.get("id")
        if user_id is None:
            return True

        # Short-TTL cache: a recent successful verify lets us skip the DB round
        # trip for the same session. TTL is short so a password change is
        # detected within a few seconds.
        session_id = request._admin_session_id
        now = _time.monotonic()
        if session_id:
            expiry = self._hash_verify_cache.get(session_id)
            if expiry is not None:
                if expiry > now:
                    return True
                # Expired — drop the stale entry before re-verifying.
                self._hash_verify_cache.pop(session_id, None)

        try:
            db = self._get_db()
            row = await db.query_one(
                "SELECT password_hash FROM hyper_users WHERE id = $1", user_id
            )
        # blind-except: session hash re-verification fails CLOSED on any DB error — the handler denies the request (below) rather than skipping password-change invalidation, so no auth bypass is possible.
        except Exception:
            # DB error — fail CLOSED. Availability must not trump auth: allowing
            # the request through here would skip session-invalidation on a
            # changed password. Deny and let the caller redirect to login.
            _logger.warning(
                "admin: session-hash verify failed (DB error); denying request"
            )
            return False

        if row is None:
            return False  # User deleted

        current_pw_hash = row["password_hash"] if isinstance(row, dict) else row[0]
        expected = session_auth_hash_with_key(current_pw_hash, self._signing_key)
        if not hmac.compare_digest(stored_hash, expected):
            # Password changed — invalidate this session
            if session_id:
                self._hash_verify_cache.pop(session_id, None)
                store = self._get_session_store()
                store.delete(session_id)
            return False

        if session_id:
            self._hash_verify_cache[session_id] = now + _HASH_VERIFY_TTL
        return True

    async def _load_user_permissions(self, user):
        """Load user's permissions from DB and cache in user dict.

        Resolution is delegated to :class:`PermissionChecker` — the single
        authority for the hierarchical role walk — so the admin sees exactly
        the permission set the rest of the framework sees, including tenant
        scoping: a role granted inside one organization counts only under that
        organization's context, never on the global admin surface.

        Stores the result as ``user["_permissions"]`` (a set of bare codenames,
        which is what :meth:`_user_has_perm` matches against) and the scope it
        was resolved under as ``user["_permissions_tenant"]``, so switching
        tenant context mid-request re-resolves instead of serving another
        scope's set. Called lazily on first permission check per request.
        """
        if user is None:
            return
        # A superuser's checks never read the set (`_user_has_perm` and
        # `_get_model_perms` answer yes before looking), so it is not resolved.
        if user.get("is_superuser"):
            return

        # The scope is the tenant's kind AND id: a set resolved in organization
        # 7 is not plain tenant 7's answer.
        scope = active_tenant_key()
        if "_permissions" in user and user.get("_permissions_tenant") == scope:
            return

        user_id = user.get("id")
        if user_id is None:
            # A session naming no user holds no grants. Leaving the set unset
            # handed the decision to `_user_has_perm`'s is_staff fallback, which
            # answers "every permission" — so the one session the checker could
            # not resolve was the one that got everything.
            user["_permissions"] = set()
            user["_permissions_tenant"] = scope
            return

        try:
            checker = PermissionChecker(self._get_db())
            qualified = await checker._get_all_permissions(_PermUser(user_id))
            # The checker qualifies every codename as "<model>.<codename>";
            # the admin matches bare codenames (e.g. "view_product").
            user["_permissions"] = {p.rpartition(".")[2] for p in qualified}
            user["_permissions_tenant"] = scope
        except DatabaseError as exc:
            # Only permission tables that do not exist yet mean "no RBAC here":
            # the admin then degrades to plain is_staff access. Any other
            # failure — the database unreachable, a query error — propagates.
            # Catching everything made a database outage grant a staff user
            # every permission, and left a set resolved for ANOTHER tenant
            # scope standing as this scope's answer.
            if not is_undefined_table(exc):
                raise
            user.pop("_permissions", None)
            user.pop("_permissions_tenant", None)

    async def _refresh_stale_session(self, request, data):
        """Re-materialize an admin session whose stamped auth epoch is stale.

        Login freezes the administrator's roles into the session so the panel
        costs no role query per page, and stamps the auth epoch it froze them
        at. A bump means that set MOVED — a role granted or revoked, a
        permission added to a group they are in — and the session must not
        serve another page on the old one.

        Stale is not revoked. This panel used to answer a stale stamp by
        deleting the session, so an administrator given a role by somebody else
        was thrown back to the login page mid-edit, and the two answers the
        panel had to an authorization change — this one and the registered
        store hook — were both "sign them out". The set is recomputed instead,
        exactly as the login computes it: the roles are re-read, the staff and
        superuser flags derived from them, and the resolved permission set
        dropped so the next check re-resolves it. The request then carries on
        under the privileges that are now true, and the administrator keeps the
        page they were working in.

        Returns None — and the caller then redirects to login — when the user
        no longer holds a role that opens this panel at all, or when the roles
        cannot be read. Those are the cases where "sign in again" is the honest
        answer. Ending the session outright is still ``end_user_sessions``,
        which fires the store hook this panel registers.
        """
        if not self._require_auth:
            return data

        user_id = data.get("id")
        # The one freshness decision every session surface asks: the user's
        # epoch and the policy generation this session was stamped with,
        # against the live pair read from wherever the epochs live — not from
        # this process's snapshot, which can only be too LOW, and too low here
        # would mean no rebuild at all. Under a shared store the read is reused
        # for AUTH_EPOCH_LOCAL_TTL_SECONDS seconds, the bound on how long a change made
        # by another app server can go unseen here.
        stamp = await stale_authorization_stamp(data, user_id)
        if stamp is None:
            return data

        store = self._get_session_store()
        session_id = request._admin_session_id
        try:
            checker = PermissionChecker(self._get_db())
            roles = frozenset(await checker.get_user_group_names(user_id))
        # blind-except: a rebuild that cannot read the roles must fall back to
        # the refusal this replaced, never to serving the set the bump
        # invalidated. The cause is logged with its traceback.
        except Exception:
            _logger.opt(exception=True).warning(
                "admin: session rebuild failed for user_id={uid}; "
                "treating the session as finished",
                uid=user_id,
            )
            roles = frozenset()

        if not roles & _ADMIN_LOGIN_ROLES:
            if session_id:
                self._hash_verify_cache.pop(session_id, None)
                store.delete(session_id)
            return None

        data["is_staff"] = True
        data["is_superuser"] = "superuser" in roles
        data["groups"] = sorted(roles)
        # The resolved permission set is the other thing frozen here, and the
        # bump is exactly the news that it moved. Dropping it makes the next
        # permission check re-resolve from the database.
        data.pop("_permissions", None)
        data.pop("_permissions_tenant", None)
        # Stamped with the pair this request READ, so the rebuild happens once
        # per change rather than once per page.
        stamp.write(data)
        if session_id:
            store.update(session_id, data)
        return data

    async def _require_staff_or_redirect(self, request):
        """Returns a redirect Response to login if not staff, else None.

        Three questions, in order: is there a session at all and does it say
        staff; do the privileges it froze still describe this user; and is the
        password it was issued against still the current one. The last two need
        the database, which is why this gate is where they are asked.
        """
        user = self._check_auth(request)
        if user is None:
            return Response.redirect(f"{self.prefix}/login/?next={request.path}")

        # Whether the frozen authorization set is still the true one, and a
        # rebuild rather than a sign-out when it is not.
        user = await self._refresh_stale_session(request, user)
        if user is None:
            return Response.redirect(f"{self.prefix}/login/?next={request.path}")

        # Verify session auth hash (async — needs DB for current password_hash)
        if not await self._check_auth_with_hash_verify(request, user):
            return Response.redirect(f"{self.prefix}/login/?next={request.path}")

        # Per-request only. NEVER stash the acting user on instance state: under
        # free-threaded / concurrent execution a shared slot can be read by
        # another in-flight request (e.g. the escalation guard) and leak an
        # unrelated user's privileges. The request object is the single source
        # of truth for "who is acting".
        request._admin_user = user
        return None

    def _get_model_perms(self, config, request):
        """Get permission flags for the current user on a given model.

        Returns a dict with can_add, can_change, can_delete, can_view booleans.
        Superusers and anonymous (require_auth=False) get all permissions.
        Staff users are checked against the permission system when a
        PermissionChecker is configured, otherwise get full access (Django default).
        """
        user = request._admin_user
        if user is None:
            user = self._check_auth(request)

        # No auth required or superuser — full access
        if not self._require_auth or (user and user.get("is_superuser")):
            return {
                "can_add": True,
                "can_change": True,
                "can_delete": True,
                "can_view": True,
            }

        if user is None:
            return {
                "can_add": False,
                "can_change": False,
                "can_delete": False,
                "can_view": False,
            }

        # Check if we have cached permissions on the request
        cache_key = f"_perms_{config.slug}"
        # dynamic-attr: cache_key is a per-model name computed at runtime (_perms_<slug>); per-request permission memo stashed on the request under that dynamic key
        cached = getattr(request, cache_key, None)
        if cached is not None:
            return cached

        # The one naming rule (Meta.permission_name, else the class name), so
        # the admin asks for the permission REST asks for, whatever slug the
        # panel registered the model under.
        model_name = model_perm_name(config.model_class)
        perms = {
            "can_add": self._user_has_perm(user, f"add_{model_name}"),
            "can_change": self._user_has_perm(user, f"change_{model_name}"),
            "can_delete": self._user_has_perm(user, f"delete_{model_name}"),
            "can_view": self._user_has_perm(user, f"view_{model_name}"),
        }

        # Cache on request to avoid re-checking within same request
        with contextlib.suppress(AttributeError, TypeError):
            # dynamic-attr: memoize the per-model permission dict on the request under the runtime-computed cache_key
            setattr(request, cache_key, perms)

        return perms

    async def _require_view_or_403(self, config, request) -> Response | None:
        """Enforce per-model ``view`` permission on GET handlers.

        ``_auth_wrap`` only gates on is_staff, so without this every staff user
        could read EVERY registered model (including the user table) via its
        list/detail/history/autocomplete endpoints. Mutations already funnel
        through ``_enforce_post_security``; this is the read-side counterpart.

        Loads the user's permission set first (otherwise ``_get_model_perms``
        falls back to "staff => all perms"), then returns a 403 Response when the
        user lacks ``view_<model>``, or None when access is allowed.
        """
        user = request._admin_user or self._check_auth(request)
        await self._load_user_permissions(user)
        perms = self._get_model_perms(config, request)
        if not perms.get("can_view"):
            return Response.error(403, "Permission denied: can_view")
        return None

    def _user_has_perm(self, user, perm_codename):
        """Check if a user dict has a given permission.

        Checks user's permission set if available (loaded by auth middleware),
        otherwise falls back to is_staff granting all permissions (Django default).
        """
        if user.get("is_superuser"):
            return True

        # Check explicit permissions if loaded (from hyper_user_permissions + hyper_group_permissions)
        user_perms = user.get("_permissions")
        if user_perms is not None:
            # Explicit permission set — check against it
            return perm_codename in user_perms

        # Fallback: staff users get all admin permissions
        # is_staff grants admin-site access
        # To enable granular RBAC, load permissions into user["_permissions"]
        # via the auth middleware or PermissionChecker.
        return bool(user.get("is_staff"))

    # ── Login / Logout ────────────────────────────────────────────────────

    async def _login_page(self, request):
        """Render the login form."""
        html = self.engine.render_string(
            TEMPLATE_LOGIN,
            self._login_context(request),
        )
        return Response.html(html)

    def _login_context(self, request, error: str = "") -> dict[str, str]:
        """Build context dict for the login template with CSRF token."""
        csrf_token = self._generate_csrf_token(request)
        return {
            "admin_title": self.title,
            "error": error,
            "csrf_token": csrf_token,
            "csrf_input": f'<input type="hidden" name="_csrf_token" value="{csrf_token}">',
        }

    async def _login_handler(self, request):
        """Process login form submission."""
        form_data = await request.form()
        raw_user = form_data.get("username", "")
        raw_pass = form_data.get("password", "")
        username = raw_user[0] if isinstance(raw_user, list) else raw_user
        password = raw_pass[0] if isinstance(raw_pass, list) else raw_pass

        # SECURITY (login CSRF) — INTENTIONALLY NOT ENFORCED here, unlike the
        # authenticated add/edit/delete POST handlers. The admin CSRF token is
        # HMAC-bound to the admin SESSION cookie (see _generate_csrf_token), but
        # login is pre-auth: there is no admin session cookie yet, so the token
        # degrades to a single constant shared by every anonymous client. A real
        # login-CSRF attacker can trivially fetch that constant from the public
        # login page, so verifying it stops no attack — while enforcing it WOULD
        # break legitimate programmatic logins that POST credentials directly
        # without first GETting the form (e.g. Session-based API clients and the
        # e2e suites). Meaningful login-CSRF protection would require a distinct
        # pre-session CSRF cookie, which this token scheme does not provide.
        # Post-login, every mutating admin endpoint IS CSRF-protected via
        # _enforce_post_security. Password entropy + the brute-force lockout are
        # the real controls on this endpoint. (self._verify_csrf_token still
        # exists and gates the authenticated handlers.)

        if not username or not password:
            html = self.engine.render_string(
                TEMPLATE_LOGIN,
                self._login_context(request, "Username and password are required."),
            )
            # error-contract: HTML admin surface — a browser panel, not an API
            return Response.html(html, status=400)

        # Authenticate against hyper_users table
        db = self._get_db()
        checker = PermissionChecker(db)
        user_dict = await checker.authenticate(username, password)

        if user_dict is None:
            html = self.engine.render_string(
                TEMPLATE_LOGIN,
                self._login_context(request, "Invalid username or password."),
            )
            # error-contract: HTML admin surface — a browser panel, not an API
            return Response.html(html, status=400)

        # Staff access is decided by the RBAC role, not by the column. The two
        # used to disagree — this panel's user form wrote the column, its bulk
        # action wrote the role, and nothing kept them equal — while every other
        # gate in the platform (Require.staff, rest.IsAdminUser,
        # SessionUser.is_staff) reads the role. A de-escalation that cleared
        # only the column therefore left this panel as the one door still open.
        # The column is now written by the same call that writes the role, and
        # this gate reads the role.
        # The authorization stamp is read BEFORE the roles it will describe: a
        # change committing in between then leaves the session stamped behind
        # what it read — one rebuild on the next page — never ahead of it.
        stamp = await live_authorization_stamp(user_dict["id"])
        roles = frozenset(await checker.get_user_group_names(user_dict["id"]))
        if not roles & _ADMIN_LOGIN_ROLES:
            html = self.engine.render_string(
                TEMPLATE_LOGIN,
                self._login_context(request, "You do not have staff access."),
            )
            # error-contract: HTML admin surface — a browser panel, not an API
            return Response.html(html, status=403)

        # Create session with session auth hash for password change detection.
        # The hash is HMAC(secret, password_hash) — when the password changes,
        # the hash changes, and _check_auth silently invalidates the session.
        password_hash = user_dict.get("password_hash", "")
        session_data = {
            "id": user_dict["id"],
            "username": user_dict["username"],
            # Derived from the roles this login just read, so the panel's
            # session and SessionUser.is_staff answer one question one way.
            "is_staff": True,
            "is_superuser": "superuser" in roles,
            # bounded: the roles this login just read out of the RBAC tables for
            # this user — rows an administrator created, not anything the login
            # request chose
            "groups": sorted(roles),
        }
        # Stamp the pair this login froze the roles above at, read from the
        # same authority the gate compares it against. Once either advances — a
        # change to this user, or to the policy, made here or by another app
        # server — the gate re-materializes the session under the set that is
        # then true, or ends it when there is nothing left to rebuild for.
        stamp.write(session_data)
        if password_hash:
            session_data["_session_auth_hash"] = session_auth_hash_with_key(
                password_hash, self._signing_key
            )
        store = self._get_session_store()
        session_id = store.create(session_data)
        signed = sign_data_with_key(session_id, self._signing_key)

        next_url = request.GET.get("next", f"{self.prefix}/")
        # SECURITY: Prevent open redirect — only allow safe relative URLs
        if not is_safe_redirect_url(next_url):
            next_url = f"{self.prefix}/"
        resp = Response.redirect(next_url)
        resp.headers["set-cookie"] = (
            f"{ADMIN_SESSION_COOKIE}={signed}; Path=/; HttpOnly; SameSite=Lax; Max-Age={store.max_age}"
        )
        return resp

    async def _logout_handler(self, request):
        """Log out and redirect to login page."""
        cookie = request.cookies.get(ADMIN_SESSION_COOKIE)
        if cookie:
            session_id = verify_signed_data_with_key(cookie, self._signing_key)
            if session_id:
                store = self._get_session_store()
                store.delete(session_id)

        resp = Response.redirect(f"{self.prefix}/login/")
        resp.headers["set-cookie"] = f"{ADMIN_SESSION_COOKIE}=; Path=/; Max-Age=0"
        return resp

    @staticmethod
    def _check_config(
        model_name,
        field_names,
        *,
        list_display=None,
        search_fields=None,
        list_filter=None,
        list_editable=None,
        readonly_fields=None,
        fieldsets=None,
    ):
        """Validate admin configuration at register() time.

        Raises ValueError with a clear message if config references nonexistent fields
        or has invalid combinations (like list_editable on a readonly field).
        """
        errors = []

        # NOTE: list_display is intentionally NOT validated here. Entries may be
        # model fields, config-method names, or standalone callables resolved
        # from list_display_callables, none of which are visible from this
        # staticmethod. Unknown entries are handled at render time.

        if search_fields:
            for f in search_fields:
                if f not in field_names:
                    errors.append(
                        f"search_fields: '{f}' is not a field on {model_name}"
                    )

        if list_filter:
            for f in list_filter:
                if f not in field_names:
                    errors.append(f"list_filter: '{f}' is not a field on {model_name}")

        if list_editable:
            for f in list_editable:
                if f not in field_names:
                    errors.append(
                        f"list_editable: '{f}' is not a field on {model_name}"
                    )
                if readonly_fields and f in readonly_fields:
                    errors.append(
                        f"list_editable: '{f}' cannot be both editable and readonly on {model_name}"
                    )
                if list_display and f not in list_display:
                    errors.append(
                        f"list_editable: '{f}' must be in list_display to be editable on {model_name}"
                    )

        if readonly_fields:
            for f in readonly_fields:
                if f not in field_names:
                    errors.append(
                        f"readonly_fields: '{f}' is not a field on {model_name}"
                    )

        if fieldsets:
            for fs in fieldsets:
                for f in fs.fields:
                    # Skip virtual fields (start with _) — these are added dynamically
                    if f.startswith("_"):
                        continue
                    if f not in field_names:
                        errors.append(
                            f"fieldset '{fs.title or '(unnamed)'}': '{f}' is not a field on {model_name}"
                        )

        if errors:
            raise ValueError(
                f"Admin configuration errors for {model_name}:\n"
                + "\n".join(f"  - {e}" for e in errors)
            )

    def _auth_wrap(self, handler):
        """Wrap an async handler with auth checking. Redirects to login if not staff.

        Accepts **kwargs from router path params but doesn't forward them —
        admin handlers read path_params from request.path_params instead.
        """

        async def wrapped(request, **_kwargs):
            redirect = await self._require_staff_or_redirect(request)
            if redirect:
                return redirect
            return await handler(request)

        return wrapped

    def _auth_wrap_superuser(self, handler, *, mutating: bool):
        """Auth wrapper for the admin pages only a superuser may use.

        The staff gate first (redirect to login), then the acting user must be
        a superuser (403 otherwise — fail closed on a session that does not
        say so), then, for a state-changing POST, the admin's CSRF token.
        """

        async def wrapped(request, **_kwargs):
            redirect = await self._require_staff_or_redirect(request)
            if redirect:
                return redirect
            if not _acting_superuser(request):
                return Response.error(403, "Permission denied: superuser")
            if mutating:
                await request.form()
                if not self._verify_csrf_token(request):
                    return Response.error(403, "CSRF token invalid")
            return await handler(request)

        return wrapped

    def _auth_wrap_action(self, handler, slug, required_perm):
        """Auth wrapper for MUTATING custom ``model_action`` endpoints.

        Mirrors the built-in POST handlers: staff redirect first, then per-model
        permission + CSRF via ``_enforce_post_security``. When ``slug`` is not a
        registered admin model there is no per-model perm to enforce, so we fall
        back to CSRF-only on top of the staff gate (still closing the CSRF hole).
        Path params are read by the handler from ``request.path_params`` exactly
        as with ``_auth_wrap`` — the calling convention is unchanged.
        """

        async def wrapped(request, **_kwargs):
            redirect = await self._require_staff_or_redirect(request)
            if redirect:
                return redirect
            config = self._models.get(slug)
            if config is not None:
                error = await self._enforce_post_security(
                    config, request, required_perm
                )
                if error:
                    return error
            else:
                # No registered model for this slug — cannot resolve a per-model
                # permission, but still enforce CSRF so the mutating endpoint is
                # not cross-site forgeable (parse the body first so the token is
                # available to _verify_csrf_token).
                await request.form()
                if not self._verify_csrf_token(request):
                    return Response.error(403, "CSRF token invalid")
            return await handler(request)

        return wrapped

    def _get_m2m_descriptors(self, model_class) -> dict[str, ManyToManyField]:
        """Find all ManyToManyField descriptors on a model class."""
        m2m = {}
        for name, val in model_class.__dict__.items():
            if isinstance(val, ManyToManyField):
                m2m[name] = val
        return m2m

    async def _load_m2m_data(self, config, pk) -> dict[str, dict]:
        """Load M2M data for edit forms: available items + selected item IDs.

        Returns: {field_name: {"available": [(id, label), ...], "selected": [id, ...]}}
        """
        if not config.filter_horizontal:
            return {}

        db = self._get_db()
        m2m_descriptors = self._get_m2m_descriptors(config.model_class)
        result = {}

        for field_name in config.filter_horizontal:
            desc = m2m_descriptors.get(field_name)
            if desc is None:
                continue

            try:
                desc._ensure_target()
            except ValueError:
                continue
            target_table = desc._target_table_name
            junction_table = desc._junction_table
            source_col = desc._source_col
            target_col = desc._target_col
            target_pk = (
                desc._target_model._meta.pk_field if desc._target_model else "id"
            )

            # Find a display column on the target (name, title, username, label,
            # codename). The probe is up to 5 SELECTs, so cache the resolved
            # column per (slug, field) — it is stable for a table's schema.
            m2m_cache_key = (config.slug, field_name)
            display_col = self._m2m_display_col_cache.get(m2m_cache_key)
            if display_col is None:
                probe = await probe_label_column(
                    db,
                    target_table,
                    ("name", "title", "username", "label", "codename"),
                    target_pk,
                    require_row=False,
                    require_text=False,
                )
                display_col = probe.column
                if probe.stable:
                    self._m2m_display_col_cache[m2m_cache_key] = display_col

            # Load all available items
            rows = await db.query(
                f"SELECT {target_pk}, {display_col} FROM {target_table} ORDER BY {display_col} LIMIT 500"
            )
            available = []
            for r in rows:
                if isinstance(r, dict):
                    vals = list(r.values())
                    available.append(
                        (vals[0], str(vals[1]) if len(vals) > 1 else str(vals[0]))
                    )
                else:
                    available.append((r[0], str(r[1]) if len(r) > 1 else str(r[0])))

            # Load selected IDs for this object
            selected_ids = []
            if pk is not None:
                sel_rows = await db.query(
                    f"SELECT {target_col} FROM {junction_table} WHERE {source_col} = $1",
                    int(pk),
                )
                for r in sel_rows:
                    val = list(r.values())[0] if isinstance(r, dict) else r[0]
                    selected_ids.append(val)

            result[field_name] = {
                "available": available,
                "selected": selected_ids,
                "label": field_name.replace("_", " ").title(),
            }

        return result

    async def _save_m2m_data(self, config, pk, form_data) -> None:
        """Save M2M selections from form data through the relation's manager.

        Each field's selection is the relation's ``set()``: the model's own
        writer of its junction, so the junction's query-cache version, and
        whatever else the relation's writes carry, are the ORM's. The source
        row and the selected targets are read through their models' querysets
        — a tenant model's rows only in the active tenant — and a selected id
        that names no row the target's queryset returns refuses the form by
        name instead of linking the source to a row it cannot see. Everything
        runs in one transaction on the admin's connection, so a failure leaves
        no half-written selection.
        """
        if not config.filter_horizontal:
            return

        db = self._get_db()
        m2m_descriptors = self._get_m2m_descriptors(config.model_class)
        model_class = config.model_class

        async with db.transaction():
            source = await (
                model_class.objects.using(db)
                .filter(
                    pk=bounded_row_id(pk, name="pk", hi=row_id_ceiling(model_class))
                )
                .first()
            )
            if source is None:
                raise AdminWriteRefused(
                    f"{config.name} {pk} is not a row this admin can write", status=404
                )
            for field_name in config.filter_horizontal:
                desc = m2m_descriptors.get(field_name)
                if desc is None:
                    continue

                desc._ensure_target()
                target_model = desc._target_model
                target_ceiling = row_id_ceiling(target_model)

                # Get selected IDs from form (multi-value field)
                raw = form_data.get(f"m2m_{field_name}")
                if raw is None:
                    selected = []
                elif isinstance(raw, list):
                    selected = [
                        bounded_row_id(v, name=field_name, hi=target_ceiling)
                        for v in raw
                        if v
                    ]
                else:
                    selected = (
                        [bounded_row_id(raw, name=field_name, hi=target_ceiling)]
                        if raw
                        else []
                    )

                targets = (
                    # bounded: one row per selected id, and the form parser
                    # caps the values one field carries (DATA_UPLOAD_MAX_NUMBER_FIELDS)
                    await target_model.objects.using(db).filter(pk__in=selected).all()
                    if selected
                    else []
                )
                found = {target.pk for target in targets}
                missing = sorted(set(selected) - found)
                if missing:
                    raise AdminWriteRefused(
                        f"{field_name}: no {target_model.__name__} "
                        f"{', '.join(str(m) for m in missing)}",
                        status=400,
                    )
                manager = desc.__get__(source, model_class)
                await manager.set(targets, db=db)

    def _post_save_redirect(self, config, request, pk, action, msg):
        """Compute redirect URL after add/change/delete based on response_* config.

        action: "add" | "change" | "delete"
        Response config values: "list" (default), "continue" (stay on edit),
        "add" (add another), or callable(request, pk) → URL string.
        """
        response_config = {
            "add": config.response_add,
            "change": config.response_change,
            "delete": config.response_delete,
        }.get(action, "list")

        if callable(response_config):
            url = response_config(request, pk)
            return Response.redirect(url)
        if response_config == "continue" and action != "delete":
            return Response.redirect(f"{self.prefix}/{config.slug}/{pk}/?msg={msg}")
        if response_config == "add" and action != "delete":
            return Response.redirect(f"{self.prefix}/{config.slug}/add/?msg={msg}")
        # Default: back to list
        return Response.redirect(f"{self.prefix}/{config.slug}/?msg={msg}")

    def _resolve_template(self, config, view_type, default_source):
        """Resolve a template with 3-level cascade: model → admin → built-in default.

        Checks for filesystem templates in order:
            1. {templates_dir}/{slug}/{view_type}.html     (per-model)
            2. {templates_dir}/admin/{view_type}.html      (site-wide admin)
            3. Built-in inline template string              (default)

        Also checks the explicit override on ModelConfig (list_template, etc.)

        The resolution is cached per (slug, view_type). File-backed results are
        revalidated by stat/mtime, so an edited template is picked up on the next
        request without paying the two exists() stats + read_text on every render
        (the common built-in-default case pays nothing after the first call).
        """
        cache_key = (config.slug if config else None, view_type)
        cached = self._template_cache.get(cache_key)
        if cached is not None:
            cpath, cmtime, csource = cached
            if cpath is None:
                # Built-in default or an inline override string — no file to
                # revalidate; the source is immutable for the process lifetime.
                return csource
            try:
                if cpath.stat().st_mtime == cmtime:
                    return csource
            except OSError:
                pass  # File vanished — fall through and re-resolve the cascade.

        def _store(path, source):
            mtime = None
            if path is not None:
                try:
                    mtime = path.stat().st_mtime
                except OSError:
                    path = None
            self._template_cache[cache_key] = (path, mtime, source)
            return source

        # Check explicit override first
        # dynamic-attr: template override attr name is composed from view_type at runtime (<view_type>_template) on the per-model config
        override = getattr(config, f"{view_type}_template", None) if config else None
        if override:
            # Could be a file path or a template string
            template_path = (
                Path(self.app.templates_dir or "templates") / override
                if self.app.templates_dir
                else None
            )
            if template_path and template_path.exists():
                return _store(template_path, template_path.read_text())
            # Treat as inline template string
            return _store(None, override)

        # 3-level filesystem cascade
        templates_dir = self.app.templates_dir or "templates"
        if config:
            paths = [
                Path(templates_dir) / config.slug / f"{view_type}.html",
                Path(templates_dir) / "admin" / f"{view_type}.html",
            ]
            for p in paths:
                if p.exists():
                    return _store(p, p.read_text())

        return _store(None, default_source)

    def _render(self, template_source, context, config=None, *, request):
        """Render a template string with context + media injection."""
        ctx = self._base_context(request)
        ctx.update(context)
        # Inject per-model media
        media_html = ""
        if config:
            for css in config.media_css:
                media_html += f'<link rel="stylesheet" href="{css}">\n'
            for js in config.media_js:
                media_html += f'<script src="{js}"></script>\n'
        ctx["extra_media"] = media_html
        return self.engine.render_string(template_source, ctx)

    # ── Dashboard ─────────────────────────────────────────────────────────

    async def _dashboard(self, request):
        redirect = await self._require_staff_or_redirect(request)
        if redirect:
            return redirect

        models_info = []
        for cfg in self._models.values():
            models_info.append(
                {
                    "slug": cfg.slug,
                    "name": cfg.name,
                    "field_count": cfg.field_count,
                    "read_only": cfg.read_only,
                }
            )

        # Recent activity from the audit log. The table is provisioned with
        # the RBAC tables (``hyper setup`` / ``ensure_rbac_tables``); a render
        # only reads it.
        recent_activity = []
        db = self._get_db()
        if db is not None:
            recent_activity = await _recent_activity(db)

        ctx = self._base_context(request)
        ctx["title"] = "Dashboard"
        ctx["models"] = models_info
        ctx["admin_user"] = request._admin_user
        ctx["recent_activity"] = recent_activity
        ctx["has_auth_models"] = self._has_auth_models
        ctx["has_cache_dashboard"] = self._has_cache_dashboard
        html = self._render(TEMPLATE_DASHBOARD, ctx, request=request)
        return Response.html(html)

    # ── List View ─────────────────────────────────────────────────────────

    async def _build_list_context(self, config, request):
        """Build the template context for list views (shared by full + partial)."""
        # Per-model view permission — is_staff alone must not grant read access
        # to every model. Covers both the full list view and the HTMX partial.
        denied = await self._require_view_or_403(config, request)
        if denied is not None:
            return denied

        db = self._get_db()
        meta = config.model_class._meta

        # A page number that does not parse, or names no page any listing can
        # reach (past REQUEST_MAX_OFFSET), is the 400 naming ``page`` — never
        # read as page 1. One past the last page is a stale link and is
        # clamped below, once the count is known (page_window).
        page = bounded_int(
            request.GET.get("page", "1") or "1", name="page", lo=1, hi=max_offset()
        )
        default_sort = config.ordering or meta.pk_field
        sort_field = request.GET.get("sort", default_sort)
        # SECURITY: Validate sort_field against model columns to prevent SQL injection
        if sort_field.lstrip("-") not in meta.column_names:
            sort_field = meta.pk_field
        # sortable_by is an allow-list, so a column it omits must not sort even
        # when the query string asks for it — otherwise hiding the header link
        # would be decoration rather than a restriction. The configured default
        # ordering always stands, it is the admin's own choice.
        elif not config.column_is_sortable(sort_field.lstrip("-")):
            sort_field = default_sort
        sort_dir = request.GET.get("dir", "asc")
        # DoS: cap search length. Each searchable field runs `::text ILIKE '%q%'`
        # (a full scan), so an unbounded `q` is a cheap way to force expensive
        # queries. Mirror the REST layer's 200-char cap.
        search_query = request.GET.get("q", "")[:_ADMIN_MAX_SEARCH_LENGTH]

        if sort_field.startswith("-"):
            sort_field = sort_field[1:]
            if sort_dir == "asc":
                sort_dir = "desc"

        conditions = []
        params = []

        # Dynamic queryset filtering via get_queryset(request)
        if config.get_queryset is not None:
            qs_filter = await config.get_queryset(request)
            if qs_filter is not None:
                for col, val in qs_filter.items():
                    # SECURITY: validate column name against model columns
                    if col in meta.column_names:
                        params.append(val)
                        conditions.append(f"{col} = ${len(params)}")

        if search_query and config.searchable_fields:
            search_conds = []
            for sf in config.searchable_fields:
                params.append(f"%{search_query}%")
                search_conds.append(f"{sf}::text ILIKE ${len(params)}")
            conditions.append(f"({' OR '.join(search_conds)})")

        active_filters = {}
        for ff in config.list_filter:
            fval = request.GET.get(f"filter_{ff}", "")
            active_filters[ff] = fval
            if fval:
                params.append(fval)
                conditions.append(f"{ff}::text = ${len(params)}")

        # Auto-scope to current tenant if model uses TenantMixin
        inject_tenant_condition(config.model_class, conditions, params)
        # The rows the model itself reads: not soft-deleted, current versions.
        conditions.extend(_live_row_conditions(config.model_class))

        # Date hierarchy filtering. dh_* come straight off the query string, so
        # validate before int(): a non-numeric ?dh_year=x must be a 400, not an
        # uncaught ValueError bubbling to a 500.
        date_hierarchy_data = None
        if config.date_hierarchy:
            dh_field = config.date_hierarchy
            try:
                dh_year = _optional_int(request.GET.get("dh_year", ""))
                dh_month = _optional_int(request.GET.get("dh_month", ""))
                dh_day = _optional_int(request.GET.get("dh_day", ""))
            except ValueError:
                # error-contract: HTML admin surface — a browser panel, not an API
                return Response.html(
                    "Invalid date hierarchy parameter — "
                    "dh_year/dh_month/dh_day must be integers.",
                    status=400,
                )

            if dh_year:
                params.append(dh_year)
                conditions.append(f"EXTRACT(YEAR FROM {dh_field}) = ${len(params)}")
            if dh_month:
                params.append(dh_month)
                conditions.append(f"EXTRACT(MONTH FROM {dh_field}) = ${len(params)}")
            if dh_day:
                params.append(dh_day)
                conditions.append(f"EXTRACT(DAY FROM {dh_field}) = ${len(params)}")

            # Build navigation data (tenant-scoped via parameterized queries)
            if dh_year and dh_month:
                # Show days in this month
                dh_conds: list[str] = [
                    f"EXTRACT(YEAR FROM {dh_field}) = $1",
                    f"EXTRACT(MONTH FROM {dh_field}) = $2",
                ]
                dh_params: list[object] = [dh_year, dh_month]
                inject_tenant_condition(config.model_class, dh_conds, dh_params)
                day_sql = (
                    f"SELECT DISTINCT EXTRACT(DAY FROM {dh_field})::int AS d "
                    f"FROM {meta.table} WHERE {' AND '.join(dh_conds)} ORDER BY d"
                )
                day_rows = await db.query(day_sql, *dh_params)
                # bounded: DISTINCT EXTRACT(DAY …) over one month — at most 31
                # rows of one column each, whatever year and month were asked for
                days = [
                    r[0] if not isinstance(r, dict) else list(r.values())[0]
                    for r in day_rows
                ]
                date_hierarchy_data = {
                    "level": "day",
                    "year": dh_year,
                    "month": dh_month,
                    # bounded: one item per day in a month, at most 31
                    "items": [{"value": d, "label": str(d)} for d in days],
                    "active_day": dh_day,
                }
            elif dh_year:
                # Show months in this year
                dhm_conds: list[str] = [f"EXTRACT(YEAR FROM {dh_field}) = $1"]
                dhm_params: list[object] = [dh_year]
                inject_tenant_condition(config.model_class, dhm_conds, dhm_params)
                month_sql = (
                    f"SELECT DISTINCT EXTRACT(MONTH FROM {dh_field})::int AS m "
                    f"FROM {meta.table} WHERE {' AND '.join(dhm_conds)} ORDER BY m"
                )
                month_rows = await db.query(month_sql, *dhm_params)
                # bounded: DISTINCT EXTRACT(MONTH …) over one year — at most 12
                # rows of one column each, whatever year was asked for
                months = [
                    r[0] if not isinstance(r, dict) else list(r.values())[0]
                    for r in month_rows
                ]
                month_names = [
                    "",
                    "Jan",
                    "Feb",
                    "Mar",
                    "Apr",
                    "May",
                    "Jun",
                    "Jul",
                    "Aug",
                    "Sep",
                    "Oct",
                    "Nov",
                    "Dec",
                ]
                date_hierarchy_data = {
                    "level": "month",
                    "year": dh_year,
                    # bounded: one item per month in a year, at most 12
                    "items": [{"value": m, "label": month_names[m]} for m in months],
                    "active_month": dh_month,
                }
            else:
                # Show years
                dhy_conds: list[str] = [f"{dh_field} IS NOT NULL"]
                dhy_params: list[object] = []
                inject_tenant_condition(config.model_class, dhy_conds, dhy_params)
                year_sql = (
                    f"SELECT DISTINCT EXTRACT(YEAR FROM {dh_field})::int AS y "
                    f"FROM {meta.table} WHERE {' AND '.join(dhy_conds)} ORDER BY y"
                )
                year_rows = await db.query(year_sql, *dhy_params)
                years = [
                    r[0] if not isinstance(r, dict) else list(r.values())[0]
                    for r in year_rows
                ]
                date_hierarchy_data = {
                    "level": "year",
                    "items": [{"value": y, "label": str(y)} for y in years],
                }

        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        # Only pay for COUNT(*) when the template will actually show a total.
        # With show_full_result_count=False the count is never rendered, so the
        # scan is pure waste on large tables.
        if config.show_full_result_count:
            total = await db.query_val(
                f"SELECT COUNT(*) FROM {meta.table} {where_clause}", *params
            )
        else:
            total = None

        # A changelist page link goes stale as rows are deleted or a filter
        # narrows, so with the count known a page past the end reads the LAST
        # page (page_window(clamp=True)) rather than an empty one or a 404 —
        # which also keeps a huge ?page from becoming an OFFSET past the data.
        # Without the count (show_full_result_count off) the page is bounded
        # by REQUEST_MAX_OFFSET where it was parsed.
        num_pages: int | None = None
        if total is not None:
            window = page_window(page, int(total), config.per_page, clamp=True)
            page, num_pages, offset = window.number, window.num_pages, window.offset
        else:
            offset = page_offset(page, config.per_page)

        order = "ASC" if sort_dir == "asc" else "DESC"
        data_sql = (
            f"SELECT * FROM {meta.table} {where_clause} "
            f"ORDER BY {sort_field} {order} "
            f"LIMIT {config.per_page} OFFSET {offset}"
        )
        rows_raw = await db.query(data_sql, *params)

        # Dynamic columns via get_list_display(request)
        if config.get_list_display is not None:
            dynamic_cols = config.get_list_display(request)
            field_by_name = config._field_by_name
            columns = []
            for col_name in dynamic_cols:
                af = field_by_name.get(col_name)
                if af:
                    columns.append(
                        {
                            "name": col_name,
                            "label": af.label,
                            "is_callable": False,
                            "is_sortable": config.column_is_sortable(col_name),
                        }
                    )
                elif col_name in (config.list_display_callables or {}):
                    columns.append(
                        {
                            "name": col_name,
                            "label": col_name.replace("_", " ").title(),
                            "is_callable": True,
                            "is_sortable": False,
                        }
                    )
        else:
            columns = config.display_columns
        all_col_names = meta.column_names
        editable_set = set(config.list_editable)
        field_by_name = config._field_by_name

        # Pre-load FK display names for all FK columns in list_display.
        # The display column choice (name/title/username/codename/label) is
        # cached on the ModelConfig per FK column after the first request,
        # so subsequent requests skip the up-to-5 SELECT ... LIMIT 1 probes.
        fk_lookups = {}  # {col_name: {pk_int: "display_name"}}
        fk_display_col_cache = config._fk_display_col_cache
        for col in columns:
            af = field_by_name.get(col["name"])
            if af is None or not af.foreign_key:
                continue
            fk_table = af.foreign_key
            # Collect all FK values from the result set
            fk_ids = set()
            for r in rows_raw:
                rd = dict(zip(all_col_names, r)) if not isinstance(r, dict) else r
                v = rd.get(col["name"])
                if v is not None:
                    # bounded: v is the foreign-key column of a row on this page,
                    # so it is an integer the database already holds, and there
                    # are at most per_page of them
                    fk_ids.add(int(v))
            if not fk_ids:
                continue
            # Resolved display column (cached per FK column on the config)
            display_col = fk_display_col_cache.get(col["name"])
            if display_col is None:
                probe = await probe_label_column(
                    db,
                    fk_table,
                    _LABEL_CANDIDATES,
                    "id",
                    require_row=True,
                    require_text=False,
                )
                display_col = probe.column
                if probe.stable:
                    fk_display_col_cache[col["name"]] = display_col
            # Batch load names for the FK ids in this page
            placeholders = ", ".join(f"${i + 1}" for i in range(len(fk_ids)))
            fk_rows = await db.query(
                f"SELECT id, {display_col} FROM {fk_table} WHERE id IN ({placeholders})",
                *list(fk_ids),
            )
            lookup = {}
            for fr in fk_rows:
                fk_pk = fr["id"] if isinstance(fr, dict) else fr[0]
                fk_name = fr[display_col] if isinstance(fr, dict) else fr[1]
                lookup[fk_pk] = f"{fk_name}"
            fk_lookups[col["name"]] = lookup

        rows = []
        for row in rows_raw:
            row_dict = (
                dict(zip(all_col_names, row)) if not isinstance(row, dict) else row
            )
            pk_val = row_dict.get(meta.pk_field)
            cells = []
            values = []
            for col in columns:
                if col["is_callable"]:
                    fn = config.list_display_callables.get(col["name"])
                    raw_val = fn(row_dict) if fn else ""
                else:
                    raw_val = row_dict.get(col["name"], "")

                # Build display value — resolve FK names
                if isinstance(raw_val, bool):
                    display = "✓" if raw_val else "✗"
                elif raw_val is None:
                    display = config.empty_value_display
                elif col["name"] in fk_lookups and raw_val is not None:
                    display = fk_lookups[col["name"]].get(int(raw_val), str(raw_val))
                else:
                    display = str(raw_val)
                    if len(display) > 100:
                        display = display[:100] + "..."
                values.append(display)

                # Build cell with editable info
                is_editable = col["name"] in editable_set and not col["is_callable"]
                widget = "text"
                cell_value = "" if raw_val is None else raw_val
                if is_editable:
                    af = field_by_name.get(col["name"])
                    if af is not None:
                        widget = af.widget
                        if raw_val is not None:
                            cell_value = _stored_form_value(af, raw_val)
                # Determine if this cell should be a link to the edit form
                if config.list_display_links is None:
                    # Default sentinel (not set) — first column links
                    is_link = col == columns[0]
                elif config.list_display_links is False:
                    # Explicitly disabled — no links
                    is_link = False
                else:
                    is_link = col["name"] in config.list_display_links

                cells.append(
                    {
                        "display": display,
                        "value": cell_value,
                        "raw_value": raw_val,
                        "editable": is_editable,
                        "field_name": col["name"],
                        "widget": widget,
                        "is_link": is_link,
                    }
                )
            rows.append({"pk": pk_val, "values": values, "cells": cells})

        if num_pages is not None:
            total_pages = num_pages
        else:
            # No full count computed — infer "has next page" from whether this
            # page came back full, so pagination still works without COUNT(*).
            total_pages = page + 1 if len(rows_raw) >= config.per_page else page
        page_range = list(range(max(1, page - 3), min(total_pages + 1, page + 4)))

        filters_data = []
        now = _time.monotonic()
        for ff in config.list_filter:
            af = field_by_name.get(ff)
            if af is not None:
                dist_conds: list[str] = [f"{ff} IS NOT NULL"]
                dist_params: list[object] = []
                inject_tenant_condition(config.model_class, dist_conds, dist_params)
                dist_where = " AND ".join(dist_conds)
                distinct_sql = f"SELECT DISTINCT {ff}::text FROM {meta.table} WHERE {dist_where} ORDER BY 1 LIMIT 50"
                # Short-TTL cache. The key includes the resolved params, which
                # carry the tenant scope, so cached options never leak across
                # tenants. This collapses one DISTINCT scan per filter per render
                # to at most one per TTL window.
                cache_key = (distinct_sql, tuple(dist_params))
                cached = self._filter_distinct_cache.get(cache_key)
                if cached is not None and cached[0] > now:
                    options = cached[1]
                else:
                    distinct_rows = await db.query(distinct_sql, *dist_params)
                    # bounded: the DISTINCT query above carries LIMIT 50, and
                    # each row it returns is the one column that query selected
                    options = [
                        {
                            # bounded: the row of a one-column DISTINCT query
                            "value": list(r.values())[0]
                            if isinstance(r, dict)
                            else r[0],
                            # bounded: the same one column, read again
                            "label": list(r.values())[0]
                            if isinstance(r, dict)
                            else r[0],
                        }
                        for r in distinct_rows
                    ]
                    self._filter_distinct_cache[cache_key] = (
                        now + _FILTER_DISTINCT_TTL,
                        options,
                    )
                filters_data.append(
                    {
                        "name": ff,
                        "label": af.label,
                        "options": options,
                        "active_value": active_filters.get(ff, ""),
                    }
                )

        # Build permission context
        perms = self._get_model_perms(config, request)

        # The list template renders `total` unconditionally. When the full
        # COUNT(*) is gated off (show_full_result_count=False) we never scanned
        # the table, so display the current page's row count instead of None.
        display_total = total if total is not None else len(rows_raw)

        # With the request: the list's bulk-action form (the page and its
        # HTMX partial) carries the viewer's CSRF token, or every action a
        # browser posts is refused.
        ctx = self._base_context(request)
        ctx.update(
            {
                "title": config.name,
                "model_name": config.name,
                "slug": config.slug,
                "columns": columns,
                "rows": rows,
                "total": display_total,
                "page": page,
                "total_pages": total_pages,
                "page_range": page_range,
                "sort_field": sort_field,
                "sort_dir": sort_dir,
                "search_query": search_query,
                "message": request.GET.get("msg", ""),
                "error_message": request.GET.get("err", ""),
                # The bulk actions this viewer may run: each is authorized by
                # the permission it declares (the POST checks the same), so an
                # operator who may change rows but not delete them is offered
                # the change actions and not the delete.
                "actions": [
                    {"name": a.name, "label": a.label}
                    for a in config.current_actions()
                    if perms[f"can_{a.permission}"]
                ],
                "filters": filters_data,
                "active_filters": active_filters,
                "list_editable": bool(config.list_editable),
                "read_only": config.read_only,
                "perms": perms,
                "date_hierarchy": date_hierarchy_data,
                "show_full_result_count": config.show_full_result_count,
                "sortable_by": config.sortable_by,
            }
        )
        return ctx

    def _make_list_view(self, config):
        async def list_view(request):
            ctx = await self._build_list_context(config, request)
            if isinstance(ctx, Response):
                return ctx  # e.g. 400 for a bad date-hierarchy param
            template = self._resolve_template(config, "list", TEMPLATE_LIST)
            html = self._render(template, ctx, config, request=request)
            return Response.html(html)

        return list_view

    def _selected_row_ids(self, config, selected: list[str]) -> list[int]:
        """The row ids a bulk-action form named, each bounded once.

        A form can name anything; every action — built-in or registered by an
        application — receives integers and never sees a non-id.
        """
        ceiling = row_id_ceiling(config.model_class)
        # bounded: the form parser caps the field count at
        # DATA_UPLOAD_MAX_NUMBER_FIELDS before this list exists.
        return [bounded_row_id(item, name="_selected", hi=ceiling) for item in selected]

    def _make_list_action_handler(self, config):
        """Handle bulk actions from the list view POST."""

        async def action_handler(request):
            form_data = await request.form()
            # request.form() yields one LIST per field (a form may repeat a
            # name), so the action must be unwrapped exactly as the login
            # handler unwraps its credentials — comparing the list itself to an
            # action name matches nothing, and every bulk action reads back as
            # "Unknown action".
            raw_action = form_data.get("_action", "")
            action_name = raw_action[0] if isinstance(raw_action, list) else raw_action
            # The actions offered now — a provider's (one per plan registered
            # after this model was) included.
            actions = config.current_actions()
            action = next((a for a in actions if a.name == action_name), None)
            # A read-only model has no built-in delete action; a POST naming it
            # anyway is the generic row delete asked for by hand, and is refused
            # as the per-row delete is — not reported as an unknown action.
            if (
                (config.read_only or config.authority_writer is not None)
                and action is None
                and action_name == BUILTIN_DELETE_ACTION
            ):
                return _refuse_generic_write(config, "delete", "GET, POST") or (
                    _refuse_read_only(config, "GET, POST")
                )
            # Each action is authorized by the permission it declares; a name
            # that is no action still needs a signed-in viewer and a CSRF token
            # before it is told so.
            required = f"can_{action.permission}" if action is not None else "can_view"
            error = await self._enforce_post_security(config, request, required)
            if error:
                return error
            selected = (
                form_data.getlist("_selected") if hasattr(form_data, "getlist") else []
            )

            # Fallback for form data that returns single values
            if not selected and "_selected" in form_data:
                val = form_data["_selected"]
                selected = val if isinstance(val, list) else [val]

            if not action_name:
                return Response.redirect(
                    f"{self.prefix}/{config.slug}/?err=No+action+selected"
                )
            if not selected:
                return Response.redirect(
                    f"{self.prefix}/{config.slug}/?err=No+items+selected"
                )

            if not action:
                return Response.redirect(
                    f"{self.prefix}/{config.slug}/?err=Unknown+action"
                )

            msg = await action.handler(
                config, request, self._selected_row_ids(config, selected)
            )
            safe_msg = msg.replace(" ", "+") if msg else "Action+completed"
            return Response.redirect(f"{self.prefix}/{config.slug}/?msg={safe_msg}")

        return action_handler

    # ── List Editable Save Handler ───────────────────────────────────────

    def _make_save_list_handler(self, config):
        """Handle POST from list view to save inline-edited field values.

        Form data contains fields named "{field_name}_{pk}" with edited values.
        Updates each row with its changed values in a batch.
        """

        async def save_list_handler(request):
            refused = _refuse_generic_write(config, "", "")
            if refused is not None:
                return refused
            error = await self._enforce_post_security(config, request, "can_change")
            if error:
                return error

            form_data = await request.form()
            db = self._get_db()
            meta = config.model_class._meta

            # Collect changes per PK. A form body is dict[str, list[str]], so
            # each submitted value is collapsed to the one the input carried
            # before it is coerced — coercing the list itself failed and the
            # raw list was what got written.
            changes = {}  # {pk: {field: value, ...}}
            for key, value in _form_scalars(form_data).items():
                if key.startswith("_"):
                    continue
                # Parse field_name_pk pattern
                for editable_field in config.list_editable:
                    prefix = f"{editable_field}_"
                    if key.startswith(prefix):
                        pk_str = key[len(prefix) :]
                        try:
                            # bounded: a form key that is not a decimal integer
                            # is not one of ours and is skipped, and CPython
                            # refuses a digit string past int_max_str_digits
                            # with the ValueError caught here — so the
                            # conversion cannot run away on a long key either
                            pk = int(pk_str)
                        except ValueError:
                            continue
                        if pk not in changes:
                            changes[pk] = {}
                        # Coerce the value to the right type
                        af = next(
                            (f for f in config.fields if f.name == editable_field), None
                        )
                        if af:
                            # A value that does not coerce is left as submitted;
                            # the model's validator in _update_row refuses it by
                            # name rather than letting the raw text be stored.
                            try:
                                coerced = _coerce_value(value, af.python_type)
                            except ValueError, TypeError:
                                coerced = value
                            changes[pk][editable_field] = coerced
                        else:
                            changes[pk][editable_field] = value

            # Handle checkbox fields (unchecked = not in form data)
            for editable_field in config.list_editable:
                af = next((f for f in config.fields if f.name == editable_field), None)
                if af and af.python_type is bool:
                    # For bool fields, any PK in the form that doesn't have this field
                    # means the checkbox was unchecked
                    for pk in changes:
                        if editable_field not in changes[pk]:
                            changes[pk][editable_field] = False

            # Every row is validated before any is written, so a refused value
            # on one row leaves every row as it was.
            for field_values in changes.values():
                _validated_row(config.model_class, field_values)

            # Batch update each row (tenant-scoped via _update_row)
            updated = 0
            for pk, field_values in changes.items():
                if not field_values:
                    continue
                row_values = dict(field_values)
                row_values[meta.pk_field] = pk
                await self._update_row(config, pk, row_values, request=request)
                updated += 1

                # Audit log
                await self._audit_log(
                    "change",
                    config,
                    pk,
                    str(field_values),
                    changes=field_values,
                    request=request,
                )

            msg = f"Updated+{updated}+row{'s' if updated != 1 else ''}"
            return Response.redirect(f"{self.prefix}/{config.slug}/?msg={msg}")

        return save_list_handler

    # ── Partial View (HTMX) ──────────────────────────────────────────────

    def _make_partial_view(self, config):
        """Return just the result table HTML for HTMX partial swaps."""

        async def partial_view(request):
            # Reuse the list view's data-fetching logic
            ctx = await self._build_list_context(config, request)
            if isinstance(ctx, Response):
                return ctx  # e.g. 400 for a bad date-hierarchy param
            html = self.engine.render_string(TEMPLATE_LIST_PARTIAL, ctx)
            return Response.html(html)

        return partial_view

    # ── Validate Handler (HTMX) ──────────────────────────────────────────

    def _make_validate_handler(self, config):
        """Field-level validation via HTMX — returns error or valid HTML."""

        async def validate_handler(request):
            form_data = await request.form()
            field_name = form_data.get("_field", "")
            field_value = form_data.get(field_name, "")

            af = next((f for f in config.form_fields if f.name == field_name), None)
            if not af:
                return Response.html("")

            # Type coercion check
            if field_value == "" and af.required:
                html = self.engine.render_string(
                    TEMPLATE_FIELD_ERROR, {"error": f"{af.label} is required"}
                )
                return Response.html(html)

            if field_value != "":
                try:
                    _coerce_value(field_value, af.python_type)
                    html = self.engine.render_string(TEMPLATE_FIELD_VALID, {})
                    return Response.html(html)
                except (ValueError, TypeError) as e:
                    html = self.engine.render_string(
                        TEMPLATE_FIELD_ERROR, {"error": str(e)}
                    )
                    return Response.html(html)

            return Response.html("")

        return validate_handler

    # ── FK Autocomplete (HTMX) ───────────────────────────────────────────

    def _make_slugify_handler(self, config):
        """The slug the prepopulate script fills in, by the platform's rule.

        ``GET .../slugify/?field=<target>&text=<source text>`` answers
        ``{"slug": ..., "error": ...}``: :func:`hyperdjango.slugs.slugify`
        with transliteration, cut at a word to the target field's
        ``max_length`` (50 when it declares none). A text the rule refuses
        answers an empty slug and the refusal, so the editor types one.
        """

        async def slugify_handler(request):
            denied = await self._require_view_or_403(config, request)
            if denied is not None:
                return denied
            target = request.GET.get("field", "")
            if target not in config.prepopulated_fields:
                return Response.error(
                    400, f"field: {target[:64]!r} is not a prepopulated field"
                )
            text = request.GET.get("text", "")
            if len(text) > _SLUGIFY_TEXT_MAX:
                return Response.error(
                    400, f"text: at most {_SLUGIFY_TEXT_MAX} characters"
                )
            admin_field = config._field_by_name.get(target)
            declared = admin_field.attrs.get("maxlength") if admin_field else None
            max_length = declared if isinstance(declared, int) else 50
            if not text.strip():
                return Response.json({"slug": "", "error": ""})
            try:
                slug = slugify(
                    text, max_length=max_length, transliterate=True, truncate=True
                )
            except SlugError as exc:
                return Response.json({"slug": "", "error": str(exc)})
            return Response.json({"slug": slug, "error": ""})

        return slugify_handler

    def _make_autocomplete_handler(self, config):
        """Return autocomplete search results for FK fields."""

        async def autocomplete_handler(request):
            denied = await self._require_view_or_403(config, request)
            if denied is not None:
                return denied
            field_name = request.GET.get("field", "")
            query = request.GET.get("q", "")

            # Require non-empty query to prevent full-table enumeration
            if not query or len(query.strip()) < 1:
                return Response.html("")

            # Support inline FK fields via explicit fk_table param
            fk_table_override = request.GET.get("fk_table", "")

            # Validate fk_table against known auth tables (prevent injection)
            _VALID_FK_TABLES = {
                "hyper_users",
                "hyper_groups",
                "hyper_permissions",
                "hyper_user_groups",
                "hyper_group_permissions",
                "hyper_user_permissions",
                "hyper_object_permissions",
                "hyper_permission_rules",
                "hyper_field_permissions",
            }
            if fk_table_override and fk_table_override not in _VALID_FK_TABLES:
                # Also allow any registered model table
                known_tables = {
                    m.model_class._meta.table for m in self._models.values()
                }
                if fk_table_override not in known_tables:
                    return Response.html("")

            # Find the FK field — check parent model fields first, then inline fields
            af = next((f for f in config.fields if f.name == field_name), None)
            if af and not af.foreign_key and not fk_table_override:
                return Response.html("")
            if not af and not fk_table_override:
                # Check inline model fields
                for inline in config.inlines:
                    inline_fields = _get_inline_fields(inline)
                    af = next((f for f in inline_fields if f.name == field_name), None)
                    if af and af.foreign_key:
                        break
                else:
                    if not fk_table_override:
                        return Response.html("")

            # Look up the related table
            related_table = fk_table_override or (af.foreign_key if af else "")

            related_model = _get_model_by_table(related_table)

            db = self._get_db()

            if related_model:
                related_meta = related_model._meta
                pk_col = related_meta.pk_field
                # Find a display column (name, title, username, or first str field)
                display_col = pk_col
                for col_name in _FK_DISPLAY_COLUMNS:
                    if col_name in related_meta.fields:
                        display_col = col_name
                        break
                if display_col == pk_col:
                    # Use first non-PK field
                    for col_name, fmeta in related_meta.fields.items():
                        if not fmeta.primary_key and not fmeta.auto:
                            display_col = col_name
                            break

                # Build conditions for autocomplete (tenant + search)
                ac_conditions: list[str] = []
                ac_params: list[object] = []
                inject_tenant_condition(related_model, ac_conditions, ac_params)
                if query:
                    ac_params.append(f"%{query}%")
                    ac_conditions.append(f"{display_col}::text ILIKE ${len(ac_params)}")
                ac_where = (
                    f"WHERE {' AND '.join(ac_conditions)}" if ac_conditions else ""
                )
                sql = (
                    f"SELECT {pk_col}, {display_col} FROM {related_table} "
                    f"{ac_where} ORDER BY {display_col} LIMIT 20"
                )
                rows = await db.query(sql, *ac_params)
            else:
                # Fallback: query the table directly without model
                if query:
                    sql = f"SELECT id, id::text FROM {related_table} WHERE id::text LIKE $1 LIMIT 20"
                    rows = await db.query(sql, f"%{query}%")
                else:
                    sql = f"SELECT id, id::text FROM {related_table} LIMIT 20"
                    rows = await db.query(sql)

            # Render as clickable options
            if not rows:
                return Response.html(
                    '<div style="padding:0.5rem;color:var(--muted);font-size:0.8125rem;">No results</div>'
                )

            html_parts = []
            for row in rows:
                # bounded: every autocomplete query above carries LIMIT 20 and
                # selects exactly two columns, so each row is a pair
                pk_val = row[0] if not isinstance(row, dict) else list(row.values())[0]
                # bounded: the second of the two columns that query selected
                display = row[1] if not isinstance(row, dict) else list(row.values())[1]
                # Escape pk_val too — a string/UUID PK containing " or < would
                # otherwise break out of the data-pk attribute (integer PKs are
                # safe, but the PK type is not guaranteed).
                pk_safe = html_escape(str(pk_val))
                html_parts.append(
                    f'<div data-pk="{pk_safe}" style="padding:0.375rem 0.5rem;cursor:pointer;font-size:0.875rem;" '
                    f"onmouseover=\"this.style.background='var(--hover)'\" "
                    f"onmouseout=\"this.style.background='transparent'\">"
                    f'{html_escape(str(display))} <span style="color:var(--muted);font-size:0.75rem;">#{pk_safe}</span></div>'
                )
            return Response.html("".join(html_parts))

        return autocomplete_handler

    # ── Confirm Delete Dialog (HTMX) ─────────────────────────────────────

    def _make_confirm_delete_dialog(self, config):
        """Return delete confirmation dialog HTML for HTMX modal."""

        async def confirm_delete(request):
            db = self._get_db()
            meta = config.model_class._meta
            pk = require_path_param("HyperAdmin", request.path_params, "id")

            row = await self._get_row(config, pk, request=request)
            instance_str = str(pk)
            if row:
                row_dict = (
                    dict(zip(meta.column_names, row))
                    if not isinstance(row, dict)
                    else row
                )
                # Use first string field as repr
                for f in config.fields:
                    if f.python_type is str and f.name in row_dict:
                        instance_str = str(row_dict[f.name])
                        break

            # With the request: the dialog's delete form carries the CSRF token.
            ctx = self._base_context(request)
            ctx.update(
                {
                    "model_name": config.name,
                    "slug": config.slug,
                    "pk": pk,
                    "instance_str": instance_str,
                }
            )
            html = self.engine.render_string(TEMPLATE_DELETE_DIALOG, ctx)
            return Response.html(html)

        return confirm_delete

    # ── Inline Helpers ──────────────────────────────────────────────────

    # ── History View ──────────────────────────────────────────────────────

    def _make_history_view(self, config):
        """Object history view — shows audit log for a specific object."""

        async def history_view(request):
            denied = await self._require_view_or_403(config, request)
            if denied is not None:
                return denied
            db = self._get_db()
            meta = config.model_class._meta
            pk = _parse_pk(require_path_param("HyperAdmin", request.path_params, "id"))
            if pk is None:
                # error-contract: HTML admin surface — a browser panel, not an API
                return Response.html("Not found", status=404)

            # Get object repr
            row = await self._get_row(config, pk, request=request)
            object_repr = str(pk)
            if row:
                row_dict = (
                    dict(zip(meta.column_names, row))
                    if not isinstance(row, dict)
                    else row
                )
                for f in config.fields:
                    if f.python_type is str and f.name in row_dict:
                        object_repr = str(row_dict[f.name])
                        break

            entries = await _object_history(db, config.slug, pk)

            ctx = self._base_context(request)
            ctx.update(
                {
                    "title": f"History: {object_repr}",
                    "model_name": config.name,
                    "slug": config.slug,
                    "pk": pk,
                    "object_repr": object_repr,
                    "entries": entries,
                }
            )
            html = self._render(TEMPLATE_HISTORY, ctx, config, request=request)
            return Response.html(html)

        return history_view

    # ── Audit Logging ────────────────────────────────────────────────────

    async def _audit_log(
        self,
        action: str,
        config: ModelConfig,
        object_id: int,
        object_repr: str = "",
        changes: dict[str, JSONValue] | None = None,
        request=None,
    ):
        """Record an admin add/change/delete in the activity trail.

        The event's verb is ``action``, its target the row (``config.slug``,
        ``object_id``), its actor the signed-in administrator; ``detail`` holds
        the row's display text (``repr``) and, for a change, the field diff
        (``changes``: ``{field: {"old": ..., "new": ...}}``) as each value's
        JSON form — a datetime, a Decimal or a UUID is recorded as the text the
        platform's JSON writer gives it.
        """
        # Native telemetry — bumped before the audit DB write so the
        # metric is recorded even if the audit table is unavailable.
        # Only the canonical actions are tracked and recorded.
        if action not in ("add", "change", "delete"):
            return
        _admin_actions_total.inc_tuple((config.slug, action))
        db = self._get_db()
        actor = SYSTEM_ACTOR if request is None else acting_admin_actor(request)
        detail: dict[str, JSONValue] = {"repr": object_repr or ""}
        if changes:
            detail["changes"] = fast_json_loads(fast_json_dumps(changes))

        async def write_audit_row() -> None:
            try:
                await record_activity(
                    action,
                    EntityRef(config.slug, object_id),
                    actor=actor,
                    detail=detail,
                    db=db,
                )
            # blind-except: the audit trail is a side-channel; losing an entry
            # must never break — or undo — the admin action it describes. The
            # failure is reported rather than swallowed silently.
            except Exception as exc:
                _logger.warning(
                    "Admin audit log write failed for {model}/{action}: {err}",
                    model=config.slug,
                    action=action,
                    err=exc,
                )

        # The add/edit handlers call this from INSIDE the transaction that holds
        # the row being recorded. Writing the audit row there is unsafe: any
        # failure (missing audit table, column mismatch) aborts the entire
        # PostgreSQL transaction, so the enclosing COMMIT degrades into a
        # ROLLBACK and the admin returns its success redirect having silently
        # discarded the row it just saved. A SAVEPOINT cannot rescue it either —
        # the driver recovers a failed-transaction connection by issuing a full
        # ROLLBACK. So defer the write until after COMMIT, where there is no
        # longer a data transaction to poison; if the transaction rolls back
        # instead, the pending callback is dropped and no entry is written for a
        # change that never happened. Outside a transaction (the delete handler)
        # there is nothing to defer to, so it is written immediately.
        await _defer_effect(write_audit_row, db)

    # ── Inline Helpers ──────────────────────────────────────────────────

    async def _build_inline_context(self, config, parent_pk=None):
        """Build template context for all inlines on a form."""
        inlines_ctx = []
        db = self._get_db()
        for inline in config.inlines:
            inline_fields = _get_inline_fields(inline)
            inline_meta = inline.model_class._meta
            prefix = f"inline_{inline.model_class.__name__.lower()}"
            slug = inline.model_class.__name__.lower()

            # Batch FK display resolution — 1 query per FK table instead of N+1
            fk_display_cache = {}  # {table: {pk_int: "name #pk"}}

            # Load existing rows for edit view: at most the inline's max_num,
            # never more than the platform ceiling. One row past the cap is
            # read so a parent with more children says so ("truncated") rather
            # than showing a form that looks like all of them. Saving touches
            # only the rows the form carries, so the rows not shown are left
            # exactly as they are.
            existing_rows = []
            truncated = False
            shown_cap = _inline_row_cap(inline)
            if parent_pk is not None and inline.fk_field:
                order_clause = (
                    f"ORDER BY {inline.ordering}"
                    if inline.ordering
                    else f"ORDER BY {inline_meta.pk_field}"
                )
                inl_params: list[object] = [int(parent_pk)]
                inl_tsuf = tenant_where_suffix(inline.model_class, inl_params)
                inl_params.append(shown_cap + 1)
                rows = await db.query(
                    f"SELECT * FROM {inline_meta.table} WHERE {inline.fk_field} = $1{inl_tsuf} "
                    f"{order_clause} LIMIT ${len(inl_params)}",
                    *inl_params,
                )
                if len(rows) > shown_cap:
                    truncated = True
                    # bounded: shown_cap is max_num capped by REQUEST_MAX_LIMIT
                    rows = rows[:shown_cap]
                all_cols = inline_meta.column_names

                # Collect all FK values per table, then batch-load display names
                fk_values_by_table = {}  # {table: set of pk ints}
                for row in rows:
                    row_dict = (
                        dict(zip(all_cols, row)) if not isinstance(row, dict) else row
                    )
                    for af in inline_fields:
                        if af.foreign_key:
                            val = row_dict.get(af.name)
                            if val:
                                fk_values_by_table.setdefault(
                                    af.foreign_key, set()
                                ).add(int(val))

                # One batch query per FK table
                for fk_table, pk_set in fk_values_by_table.items():
                    if not pk_set:
                        continue
                    probe = await probe_label_column(
                        db,
                        fk_table,
                        _LABEL_CANDIDATES,
                        "id",
                        require_row=True,
                        require_text=False,
                    )
                    display_col = probe.column
                    placeholders = ", ".join(f"${i + 1}" for i in range(len(pk_set)))
                    fk_rows = await db.query(
                        f"SELECT id, {display_col} FROM {fk_table} WHERE id IN ({placeholders})",
                        *list(pk_set),
                    )
                    cache = {}
                    for fr in fk_rows:
                        pk = fr["id"] if isinstance(fr, dict) else fr[0]
                        name = fr[display_col] if isinstance(fr, dict) else fr[1]
                        cache[pk] = f"{name} #{pk}"
                    fk_display_cache[fk_table] = cache

                for idx, row in enumerate(rows):
                    row_dict = (
                        dict(zip(all_cols, row)) if not isinstance(row, dict) else row
                    )
                    row_fields = []
                    for af in inline_fields:
                        val = _stored_form_value(af, row_dict.get(af.name, af.default))
                        if val is None:
                            val = ""
                        display_value = str(val)
                        if af.foreign_key and val:
                            display_value = fk_display_cache.get(
                                af.foreign_key, {}
                            ).get(int(val), str(val))
                        row_fields.append(
                            {
                                "name": af.name,
                                "widget": af.widget,
                                "value": val,
                                "display_value": display_value,
                                "foreign_key": af.foreign_key,
                                "attrs": af.attrs,
                                "choices": af.choices or [],
                            }
                        )
                    existing_rows.append(
                        {
                            "index": idx,
                            "pk": row_dict.get(inline_meta.pk_field),
                            "fields": row_fields,
                        }
                    )

            # Empty rows for new entries — no more than max_num leaves room
            # for, so a one-to-one inline that has its row offers no second.
            extra = inline.extra
            if inline.max_num is not None:
                extra = max(0, min(extra, inline.max_num - len(existing_rows)))
            empty_rows = []
            for idx in range(extra):
                row_fields = []
                for af in inline_fields:
                    val = af.default if af.default is not None else ""
                    row_fields.append(
                        {
                            "name": af.name,
                            "widget": af.widget,
                            "value": val,
                            "display_value": "",
                            "foreign_key": af.foreign_key,
                            "attrs": af.attrs,
                            "choices": af.choices or [],
                        }
                    )
                empty_rows.append({"index": idx, "fields": row_fields})

            columns = [{"name": f.name, "label": f.label} for f in inline_fields]

            inlines_ctx.append(
                {
                    "slug": slug,
                    "parent_slug": config.slug,
                    "name": inline.model_class.__name__,
                    "prefix": prefix,
                    "columns": columns,
                    "rows": existing_rows,
                    "empty_rows": empty_rows,
                    "can_delete": inline.can_delete,
                    "total": len(existing_rows) + extra,
                    "initial": len(existing_rows),
                    "next_index": len(existing_rows) + extra,
                    "truncated": truncated,
                    "shown_cap": shown_cap,
                }
            )

        return inlines_ctx

    async def _inline_row(self, inline, parent_pk, row_pk) -> dict | None:
        """The stored inline row ``row_pk`` IF it belongs to ``parent_pk``.

        An inline row's primary key comes from the form, so it names any row
        of the table the poster likes; only the parent's own rows may be
        changed or deleted through the parent's form.
        """
        meta = inline.model_class._meta
        pk = bounded_row_id(
            row_pk,
            name=f"{inline.model_class.__name__} inline id",
            hi=row_id_ceiling(inline.model_class),
        )
        params: list[object] = [pk, int(parent_pk)]
        tsuf = tenant_where_suffix(inline.model_class, params)
        return await self._get_db().query_one(
            f"SELECT * FROM {meta.table} WHERE {meta.pk_field} = $1 "
            f"AND {inline.fk_field} = $2{tsuf}",
            *params,
        )

    async def _refuse_inline_overflow(
        self, config, inline, parent_pk, prefix, inline_fields, form_data
    ) -> None:
        """Refuse, before anything is written, a save that would leave the
        parent with more of this inline's rows than its ``max_num`` — the rows
        it has, less the ones the form deletes, plus the new ones it fills in.
        A one-to-one inline is capped at one, so a second profile is a form
        error rather than the UNIQUE key's failure halfway through a save."""
        params: list[object] = [int(parent_pk)]
        tsuf = tenant_where_suffix(inline.model_class, params)
        stored = await self._get_db().query_val(
            f"SELECT COUNT(*) FROM {inline.model_class._meta.table} "
            f"WHERE {inline.fk_field} = $1{tsuf}",
            *params,
        )
        deleted = 0
        idx = 0
        while f"{prefix}-{idx}-id" in form_data:
            if form_data.get(f"{prefix}-{idx}-DELETE"):
                deleted += 1
            idx += 1
        added = 0
        first_field = inline_fields[0].name if inline_fields else None
        new_idx = 0
        while (
            first_field is not None
            and f"{prefix}-new-{new_idx}-{first_field}" in form_data
        ):
            if any(
                form_data.get(f"{prefix}-new-{new_idx}-{af.name}", "")
                for af in inline_fields
            ):
                added += 1
            new_idx += 1
        if stored - deleted + added > inline.max_num:
            raise AdminWriteRefused(
                f"A {config.name} has at most {inline.max_num} "
                f"{inline.model_class.__name__} row(s)",
                status=400,
            )

    async def _save_inlines(self, config, parent_pk, form_data, request):
        """Process inline form data: create new, update existing, delete marked.

        An existing row is changed only when it belongs to this parent. An
        inline over a ``Meta.write_authority`` model is written by its
        ``InlineWriter``: a new row is the writer's ``add``, a deleted row its
        ``delete``, and an edited row both — an edit of a grant is a revoke and
        a grant, each through the authority.
        """
        db = self._get_db()
        # One value per submitted name — a form body carries a list per name,
        # and coercing the list itself failed and stored the raw list.
        form_data = _form_scalars(form_data)
        for inline in config.inlines:
            inline_fields = _get_inline_fields(inline)
            inline_meta = inline.model_class._meta
            prefix = f"inline_{inline.model_class.__name__.lower()}"
            writer: InlineWriter | None = inline.writer
            if inline.max_num is not None and inline.fk_field:
                await self._refuse_inline_overflow(
                    config, inline, parent_pk, prefix, inline_fields, form_data
                )

            # Process existing rows (update or delete)
            idx = 0
            while True:
                pk_key = f"{prefix}-{idx}-id"
                if pk_key not in form_data:
                    break
                row_pk = form_data.get(pk_key)
                stored = await self._inline_row(inline, parent_pk, row_pk)
                if stored is None:
                    raise AdminWriteRefused(
                        f"{inline.model_class.__name__} row {row_pk} is not part "
                        f"of this {config.name}",
                        status=400,
                    )

                # Check DELETE checkbox
                if form_data.get(f"{prefix}-{idx}-DELETE"):
                    if writer is not None:
                        await writer.delete(request, parent_pk, stored)
                    else:
                        await self._delete_row(
                            inline.model_class, stored[inline_meta.pk_field]
                        )
                else:
                    # Update
                    update_cols = []
                    update_vals = []
                    for af in inline_fields:
                        raw = form_data.get(f"{prefix}-{idx}-{af.name}")
                        if raw is not None:
                            try:
                                val = _coerce_value(raw, af.python_type)
                            except ValueError, TypeError:
                                val = raw
                            update_cols.append(af.name)
                            update_vals.append(val)
                    if update_cols:
                        row_values = dict(zip(update_cols, update_vals))
                        if writer is not None:
                            if any(stored.get(c) != v for c, v in row_values.items()):
                                await writer.delete(request, parent_pk, stored)
                                await writer.add(request, parent_pk, row_values)
                        else:
                            row_values[inline_meta.pk_field] = stored[
                                inline_meta.pk_field
                            ]
                            await self._update_row(
                                inline.model_class,
                                stored[inline_meta.pk_field],
                                row_values,
                            )
                idx += 1

            # Process new rows
            new_idx = 0
            while True:
                first_field = inline_fields[0].name if inline_fields else None
                if first_field is None:
                    break
                check_key = f"{prefix}-new-{new_idx}-{first_field}"
                if check_key not in form_data:
                    break

                # Check if row has any data
                has_data = False
                insert_cols = [inline.fk_field] if inline.fk_field else []
                insert_vals = [int(parent_pk)] if inline.fk_field else []
                for af in inline_fields:
                    raw = form_data.get(f"{prefix}-new-{new_idx}-{af.name}", "")
                    if raw:
                        has_data = True
                    try:
                        val = _coerce_value(raw, af.python_type) if raw else af.default
                    except ValueError, TypeError:
                        val = raw or af.default
                    insert_cols.append(af.name)
                    insert_vals.append(val)

                if has_data and writer is not None:
                    await writer.add(
                        request,
                        parent_pk,
                        {
                            col: val
                            for col, val in zip(insert_cols, insert_vals)
                            if col != inline.fk_field
                        },
                    )
                elif has_data:
                    row = _validated_row(
                        inline.model_class, dict(zip(insert_cols, insert_vals))
                    )
                    await self._create_instance(inline.model_class, row)
                new_idx += 1

    def _prepopulated_context(self, config) -> dict[str, bool | str]:
        """Build prepopulated_fields context for form templates."""
        pp = config.prepopulated_fields
        return {
            "prepopulated_fields": bool(pp),
            "prepopulated_fields_json": fast_json_dumps(pp).decode() if pp else "{}",
        }

    def _render_inline_html(self, config, inlines_ctx, *, request):
        """Pre-render the inline section HTML."""
        if not inlines_ctx:
            return ""
        ctx = self._base_context(request)
        ctx["inlines"] = inlines_ctx
        return self.engine.render_string(TEMPLATE_INLINE_SECTION, ctx)

    def _make_inline_row_handler(self, config):
        """HTMX endpoint: return a single new inline form row."""

        async def inline_row_handler(request):
            inline_slug = request.GET.get("inline", "")
            # The index names the row this new form belongs to, and every row
            # carries fields in the body that is eventually posted — so a row
            # beyond the number of fields a form may carry is not a row any
            # submission could reach. A bare int() here answered a non-numeric
            # index with a 500 and a sixty-digit one by rendering it.
            index = bounded_int(
                request.GET.get("index", "0"),
                name="index",
                lo=0,
                hi=int(get_setting("DATA_UPLOAD_MAX_NUMBER_FIELDS")),
            )

            inline = next(
                (
                    i
                    for i in config.inlines
                    if i.model_class.__name__.lower() == inline_slug
                ),
                None,
            )
            if inline is None:
                return Response.html("")

            inline_fields = _get_inline_fields(inline)
            prefix = f"inline_{inline_slug}"

            fields = []
            for af in inline_fields:
                val = af.default if af.default is not None else ""
                fields.append(
                    {
                        "name": af.name,
                        "widget": af.widget,
                        "value": val,
                        "attrs": af.attrs,
                        "choices": af.choices or [],
                    }
                )

            ctx = {
                "inline_slug": inline_slug,
                "prefix_name": prefix,
                "index": index,
                "fields": fields,
                "can_delete": inline.can_delete,
            }
            html = self.engine.render_string(TEMPLATE_INLINE_ROW, ctx)
            return Response.html(html)

        return inline_row_handler

    # ── Add View ──────────────────────────────────────────────────────────

    def _make_add_view(self, config):
        async def add_view(request):
            refused = _refuse_read_only(config, "")
            if refused is not None:
                return refused
            perms = self._get_model_perms(config, request)
            if not perms["can_add"]:
                # error-contract: HTML admin surface — a browser panel, not an API
                return Response.html(
                    "<h2>Permission denied</h2><p>You do not have permission to add this object.</p>",
                    status=403,
                )
            fk_cache, fk_ch = await self._resolve_fk_display_values(config, {})
            field_groups = self._build_form_field_groups(
                config,
                values={},
                request=request,
                obj=None,
                fk_display_cache=fk_cache,
                fk_choices=fk_ch,
            )
            inlines_ctx = await self._build_inline_context(config, parent_pk=None)
            html = self._render(
                self._resolve_template(config, "form", TEMPLATE_FORM),
                {
                    "title": f"Add {config.name}",
                    "model_name": config.name,
                    "slug": config.slug,
                    "field_groups": field_groups,
                    "inline_html": self._render_inline_html(
                        config, inlines_ctx, request=request
                    ),
                    "is_edit": False,
                    "pk": None,
                    "error": "",
                    "view_only": False,
                    "view_on_site_url": None,
                    "save_as": False,
                    "save_on_top": config.save_on_top,
                    "m2m_fields": await self._load_m2m_data(config, None),
                    "perms": perms,
                    **self._prepopulated_context(config),
                },
                config,
                request=request,
            )
            return Response.html(html)

        return add_view

    def _make_add_handler(self, config):
        async def add_handler(request):
            refused = _refuse_generic_write(config, "add", "")
            if refused is not None:
                return refused
            error = await self._enforce_post_security(config, request, "can_add")
            if error:
                return error

            db = self._get_db()
            meta = config.model_class._meta

            form_data = await request.form()
            values, error = self._parse_form_data(
                config, form_data, self._effective_readonly(config, request, None)
            )

            if error:
                # The form renders one value per field, so the submitted body
                # is collapsed the way the save path collapsed it before it is
                # handed back to the widgets.
                submitted = _form_scalars(form_data)
                fk_cache, fk_ch = await self._resolve_fk_display_values(
                    config, submitted
                )
                field_groups = self._build_form_field_groups(
                    config,
                    values=submitted,
                    request=request,
                    obj=None,
                    fk_display_cache=fk_cache,
                    fk_choices=fk_ch,
                )
                inlines_ctx = await self._build_inline_context(config, parent_pk=None)
                html = self._render(
                    self._resolve_template(config, "form", TEMPLATE_FORM),
                    {
                        "title": f"Add {config.name}",
                        "model_name": config.name,
                        "slug": config.slug,
                        "field_groups": field_groups,
                        "inline_html": self._render_inline_html(
                            config, inlines_ctx, request=request
                        ),
                        "is_edit": False,
                        "pk": None,
                        "error": error,
                    },
                    config,
                    request=request,
                )
                # error-contract: HTML admin surface — a browser panel, not an API
                return Response.html(html, status=400)

            try:
                values = await self._run_save_hooks(
                    config, request, values, False, None
                )
            except _FORM_REFUSALS as exc:
                return await self._refused_form(config, request, form_data, exc, None)

            # Atomicity: the parent INSERT, inline saves, M2M saves and the
            # audit-log write must all commit together or not at all. Wrapping
            # the whole save in one transaction keeps it all-or-nothing, so a
            # failure after the parent INSERT (e.g. a bad inline row) can never
            # leave an orphaned committed parent with no children. (Nested
            # db.transaction() calls inside the helpers become savepoints under
            # this outer BEGIN/COMMIT.)
            # Tenant ownership, stated on the values themselves, after the
            # hooks, exactly as "save as new" does: the model's save forces it
            # again (``pre_save``), but a write authority's ``add`` does not
            # necessarily save through the model, and the audit line and the
            # on_add hook read these values — a forged tenant_id field must
            # reach none of them.
            _force_tenant_column(config.model_class, values)
            # The save hooks may have changed the payload; what is bound is
            # what the validators passed.
            values = _validated_row(config.model_class, values)
            # Columns a write authority owns are inserted at their declared
            # default and then handed to that authority with the value asked for.
            owned = _split_owned(config, values, fill_defaults=True)
            try:
                async with db.transaction():
                    new_id = await self._insert_row(config, request, values)
                    if owned:
                        await config.authority_writer.columns(
                            request, new_id, owned, None
                        )
                    await self._after_add(config, request, form_data, values, new_id)
            except _FORM_REFUSALS as exc:
                return await self._refused_form(config, request, form_data, exc, None)

            return self._post_save_redirect(
                config, request, new_id, "add", f"{config.name}+created+successfully"
            )

        return add_handler

    async def _run_save_hooks(
        self, config, request, values, is_edit: bool, obj
    ) -> dict[str, object]:
        """Run the registration's save hooks over a form's values, in order.

        New-style hooks take ``(request, values, is_edit, obj)``, old-style
        ``(values, is_edit)``. A hook refuses the write by raising one of the
        form refusals (``AdminWriteRefused``); the caller re-renders the form
        with the reason.
        """
        for hook in config.save_hooks:
            if _hook_param_count(hook) >= 4:
                values = await hook(request, values, is_edit, obj)
            else:
                values = await hook(values, is_edit)
        return values

    async def _insert_row(self, config, request, values) -> int | str:
        """INSERT the add form's row, or hand it to the model's authority."""
        writer = config.authority_writer
        if writer is not None and writer.add is not None:
            return await writer.add(request, values)
        return await self._create_instance(config.model_class, values)

    async def _create_instance(
        self, model_class: type, values: dict[str, object]
    ) -> int | str:
        """Create one row from an admin form, through the model.

        The instance is constructed from the form's values — the validation
        engine and ``model_post_init`` run — and saved, so custom-field
        storage, ``pre_save``/``post_save`` (the query cache forgets the
        table), TimestampMixin and a versioned model's first version all
        apply. An auto key the form carried is left to the database. A tenant
        model's row is created in the active tenant whatever tenant_id the
        form carried: the column is forced onto the active tenant here, for
        every row the admin creates — the add form, "save as new", an inline's
        new row — and the model's save then stamps and checks it
        (``TenantMixin._scope_insert``), refusing a create with no tenant
        context at all.
        """
        meta = model_class._meta
        # bounded: _parse_form_data only ever puts a key in `values` for a
        # field the model declares, so this is the width of the table and not
        # the width of the body that was posted
        fields = {
            k: v for k, v in values.items() if k != meta.pk_field or not meta.auto_field
        }
        _force_tenant_column(model_class, fields)
        instance = model_class(**fields)
        await instance.save(db=self._get_db())
        return instance.pk

    async def _after_add(self, config, request, form_data, values, new_id) -> None:
        """The add form's children, audit line and post-save hook."""
        # Save inline data
        if config.inlines and new_id:
            await self._save_inlines(config, new_id, form_data, request)

        # Save M2M data
        if config.filter_horizontal and new_id:
            await self._save_m2m_data(config, new_id, form_data)

        # Audit log
        obj_repr = values.get(
            "name", values.get("title", values.get("username", str(new_id)))
        )
        await self._audit_log("add", config, new_id, str(obj_repr), request=request)

        # Post-save hook
        if config.on_add is not None:
            await config.on_add(request, values, new_id)

    async def _refused_form(self, config, request, form_data, exc, pk):
        """Re-render the add or edit form with an authority's refusal on it."""
        submitted = _form_scalars(form_data)
        fk_cache, fk_ch = await self._resolve_fk_display_values(config, submitted)
        field_groups = self._build_form_field_groups(
            config,
            values=submitted,
            request=request,
            obj=submitted if pk is not None else None,
            fk_display_cache=fk_cache,
            fk_choices=fk_ch,
        )
        inlines_ctx = await self._build_inline_context(config, parent_pk=pk)
        html = self._render(
            self._resolve_template(config, "form", TEMPLATE_FORM),
            {
                "title": f"{'Edit' if pk is not None else 'Add'} {config.name}",
                "model_name": config.name,
                "slug": config.slug,
                "field_groups": field_groups,
                "inline_html": self._render_inline_html(
                    config, inlines_ctx, request=request
                ),
                "is_edit": pk is not None,
                "pk": pk,
                "error": _refusal_message(exc),
            },
            config,
            request=request,
        )
        # error-contract: HTML admin surface — a browser panel, not an API
        return Response.html(html, status=_refusal_status(exc))

    # ── Edit View ─────────────────────────────────────────────────────────

    def _make_edit_view(self, config):
        async def edit_view(request):
            denied = await self._require_view_or_403(config, request)
            if denied is not None:
                return denied
            db = self._get_db()
            meta = config.model_class._meta
            pk = require_path_param("HyperAdmin", request.path_params, "id")

            # Check view-only mode: can view but not change
            perms = self._get_model_perms(config, request)
            view_only = config.read_only or (
                perms.get("can_view", True) and not perms.get("can_change", True)
            )

            row = await self._get_row(config, pk, request=request)
            if not row:
                # error-contract: HTML admin surface — a browser panel, not an API
                return Response.html("<h1>Not Found</h1>", status=404)

            row_dict = (
                dict(zip(meta.column_names, row)) if not isinstance(row, dict) else row
            )

            # Pre-populate virtual _rc_* fields from rule_config JSON on edit
            if config.slug == "permission-rules" and "rule_config" in row_dict:
                try:
                    rc = (
                        fast_json_loads(row_dict["rule_config"])
                        if isinstance(row_dict["rule_config"], str)
                        else row_dict["rule_config"]
                    )
                    rt = row_dict.get("rule_type", "")
                    if rt == "is_owner":
                        row_dict["_rc_owner_field"] = rc.get("owner_field", "user_id")
                    elif rt == "time_window":
                        row_dict["_rc_start"] = rc.get("start", "09:00")
                        row_dict["_rc_end"] = rc.get("end", "17:00")
                        row_dict["_rc_timezone"] = rc.get("timezone", "UTC")
                    elif rt == "ip_range":
                        row_dict["_rc_ranges"] = "\n".join(rc.get("ranges", []))
                    elif rt == "field_match":
                        row_dict["_rc_field"] = rc.get("field", "")
                        row_dict["_rc_values"] = "\n".join(rc.get("values", []))
                    elif rt == "custom":
                        row_dict["_rc_module"] = rc.get("module", "")
                        row_dict["_rc_function"] = rc.get("function", "")
                except ValueError, TypeError, AttributeError:
                    pass

            fk_cache, fk_ch = await self._resolve_fk_display_values(config, row_dict)
            field_groups = self._build_form_field_groups(
                config,
                values=_stored_form_values(config.form_fields, row_dict),
                request=request,
                obj=row_dict,
                fk_display_cache=fk_cache,
                fk_choices=fk_ch,
            )
            inlines_ctx = await self._build_inline_context(config, parent_pk=pk)

            # Extra links for specific models (e.g., effective perms for users)
            extra_links = []
            if config.slug == "users":
                extra_links.append(
                    {
                        "url": f"{self.prefix}/users/{pk}/effective-permissions/",
                        "label": "View Effective Permissions",
                    }
                )

            html = self._render(
                self._resolve_template(config, "form", TEMPLATE_FORM),
                {
                    "title": f"Edit {config.name}",
                    "model_name": config.name,
                    "slug": config.slug,
                    "field_groups": field_groups,
                    "inline_html": self._render_inline_html(
                        config, inlines_ctx, request=request
                    ),
                    "is_edit": True,
                    "pk": pk,
                    "error": "",
                    "view_only": view_only,
                    # The link target is derived from the stored row, so it is
                    # only as trustworthy as the row itself: allow-list the
                    # scheme before it ever reaches an href.
                    "view_on_site_url": _safe_link_url(config.view_on_site(row_dict))
                    if config.view_on_site
                    else None,
                    # "Save as new" creates a row, so the button is only offered
                    # to a user who can add — matching the handler-side gate.
                    "save_as": config.save_as and bool(perms.get("can_add")),
                    "save_on_top": config.save_on_top,
                    "extra_links": extra_links,
                    "m2m_fields": await self._load_m2m_data(config, pk),
                    **self._prepopulated_context(config),
                },
                config,
                request=request,
            )
            return Response.html(html)

        return edit_view

    def _make_edit_handler(self, config):
        async def edit_handler(request):
            refused = _refuse_generic_write(config, "change", "GET")
            if refused is not None:
                return refused
            error = await self._enforce_post_security(config, request, "can_change")
            if error:
                return error

            db = self._get_db()
            meta = config.model_class._meta
            # The row's integer key, as the delete and history handlers parse
            # it: the activity trail records the edit against it, and the
            # history page reads the row's events by the same key.
            pk = _parse_pk(require_path_param("HyperAdmin", request.path_params, "id"))
            if pk is None:
                # error-contract: HTML admin surface — a browser panel, not an API
                return Response.html("Not found", status=404)

            form_data = await request.form()

            # "Save as new" INSERTs a brand-new row, so it is an ADD operation
            # wearing an edit URL. The can_change permission that reached this
            # handler does not authorize creating rows — the audit log even
            # records the result as "add" — so gate it on can_add. CSRF was
            # already verified by the _enforce_post_security call above;
            # re-entering that helper would re-parse the body, so only the
            # permission is re-checked here.
            is_save_as = bool(config.save_as and form_data.get("_save_as"))
            if is_save_as and not self._get_model_perms(config, request).get("can_add"):
                return Response.error(403, "Permission denied: can_add")

            # A dynamic readonly rule is asked about the row as STORED: a
            # "readonly once published" rule handed the posted form would
            # answer about the attacker's values, not the row's.
            existing_obj = await self._get_row(config, pk, request=request)
            values, error = self._parse_form_data(
                config,
                form_data,
                self._effective_readonly(config, request, existing_obj),
            )

            if error:
                # The form renders one value per field, so the submitted body
                # is collapsed the way the save path collapsed it before it is
                # handed back to the widgets and to the readonly/fieldset hooks.
                submitted = _form_scalars(form_data)
                fk_cache, fk_ch = await self._resolve_fk_display_values(
                    config, submitted
                )
                field_groups = self._build_form_field_groups(
                    config,
                    values=submitted,
                    request=request,
                    obj=submitted,
                    fk_display_cache=fk_cache,
                    fk_choices=fk_ch,
                )
                inlines_ctx = await self._build_inline_context(config, parent_pk=pk)
                html = self._render(
                    self._resolve_template(config, "form", TEMPLATE_FORM),
                    {
                        "title": f"Edit {config.name}",
                        "model_name": config.name,
                        "slug": config.slug,
                        "field_groups": field_groups,
                        "inline_html": self._render_inline_html(
                            config, inlines_ctx, request=request
                        ),
                        "is_edit": True,
                        "pk": pk,
                        "error": error,
                    },
                    config,
                    request=request,
                )
                # error-contract: HTML admin surface — a browser panel, not an API
                return Response.html(html, status=400)

            # "Save as new" creates a row, so its hooks are told so: they run
            # as for the add form (is_edit False, no stored row). A hook told
            # "edit" of the original row reads that row's privilege as the
            # thing being kept — an escalation guard keeps the original's
            # is_superuser — and the copy carried it into a brand-new account.
            try:
                if is_save_as:
                    values = await self._run_save_hooks(
                        config, request, values, False, None
                    )
                else:
                    values = await self._run_save_hooks(
                        config, request, values, True, existing_obj
                    )
            except _FORM_REFUSALS as exc:
                return await self._refused_form(config, request, form_data, exc, pk)

            # save_as: INSERT as new object instead of UPDATE, exactly as the
            # add form inserts one — same atomicity (parent INSERT + audit are
            # all-or-nothing), and the columns a write authority owns go to
            # that authority, never straight into the new row.
            if is_save_as:
                # Tenant ownership: this INSERT builds its column list straight
                # from the submitted form values, bypassing the model-save path
                # that normally forces tenant_id onto the active tenant. Without
                # this the duplicate could be written into a DIFFERENT tenant via
                # a forged tenant_id form field. Every read path in this file
                # applies inject_tenant_condition; the write path needs the same
                # authority applied to the value itself.
                _force_tenant_column(config.model_class, values)
                values = _validated_row(config.model_class, values)
                owned_new = _split_owned(config, values, fill_defaults=True)
                try:
                    async with db.transaction():
                        new_id = await self._insert_row(config, request, values)
                        if owned_new:
                            await config.authority_writer.columns(
                                request, new_id, owned_new, None
                            )
                        obj_repr = values.get("name", values.get("title", str(new_id)))
                        await self._audit_log(
                            "add", config, new_id, str(obj_repr), request=request
                        )
                        if config.on_add is not None:
                            await config.on_add(request, values, new_id)
                except _FORM_REFUSALS as exc:
                    return await self._refused_form(config, request, form_data, exc, pk)
                return self._post_save_redirect(
                    config,
                    request,
                    new_id,
                    "add",
                    f"{config.name}+duplicated+successfully",
                )

            # The row as stored, read before the hooks ran, for the audit diff
            # and the authority. It is scoped by tenant + get_queryset, so None
            # means the PK is out of this admin's scope (or gone) — refuse
            # rather than UPDATE an out-of-scope row.
            old_row = existing_obj
            if old_row is None:
                # error-contract: HTML admin surface — a browser panel, not an API
                return Response.html("Not found", status=404)

            # Atomicity: the parent UPDATE, inline saves, M2M saves and the
            # audit-log write must all commit together or not at all, so a
            # failure after the UPDATE can't leave partially-applied children.
            # Columns a write authority owns are never in the UPDATE; they go to
            # that authority, against the row as stored.
            owned = _split_owned(config, values, fill_defaults=False)
            try:
                async with db.transaction():
                    writer = config.authority_writer
                    if writer is not None and writer.change is not None:
                        await writer.change(request, pk, values, old_row)
                    else:
                        # UPDATE (tenant-scoped + get_queryset-scoped via _update_row)
                        await self._update_row(config, pk, values, request=request)
                    if owned:
                        await writer.columns(request, pk, owned, old_row)
                    await self._after_change(
                        config, request, form_data, {**values, **owned}, old_row, pk
                    )
            except _FORM_REFUSALS as exc:
                return await self._refused_form(config, request, form_data, exc, pk)

            return self._post_save_redirect(
                config, request, pk, "change", f"{config.name}+updated+successfully"
            )

        return edit_handler

    async def _after_change(
        self, config, request, form_data, values, old_row, pk
    ) -> None:
        """The edit form's children, audit line (with the diff) and hook."""
        meta = config.model_class._meta
        # Save inline data
        if config.inlines:
            await self._save_inlines(config, pk, form_data, request)

        # Save M2M data
        if config.filter_horizontal:
            await self._save_m2m_data(config, pk, form_data)

        # Compute old-vs-new diff for audit log: every column the form
        # wrote, directly or through the model's write authority.
        changes_diff = {}
        # bounded: `values` carries one key per field the model declares
        update_cols = [k for k in values if k != meta.pk_field]
        for col in update_cols:
            old_val = old_row.get(col) if old_row else None
            new_val = values.get(col)
            if str(old_val) != str(new_val):
                changes_diff[col] = {"old": old_val, "new": new_val}

        obj_repr = values.get(
            "name", values.get("title", values.get("username", str(pk)))
        )
        await self._audit_log(
            "change",
            config,
            pk,
            str(obj_repr),
            changes=changes_diff,
            request=request,
        )

        # Post-save hook
        if config.on_change is not None:
            await config.on_change(request, values, pk)

    # ── Delete Handler ────────────────────────────────────────────────────

    def _make_delete_handler(self, config):
        async def delete_handler(request):
            refused = _refuse_generic_write(config, "delete", "")
            if refused is not None:
                return refused
            error = await self._enforce_post_security(config, request, "can_delete")
            if error:
                return error

            db = self._get_db()
            meta = config.model_class._meta
            pk = _parse_pk(require_path_param("HyperAdmin", request.path_params, "id"))
            if pk is None:
                # error-contract: HTML admin surface — a browser panel, not an API
                return Response.html("Not found", status=404)

            # Run delete hooks (new-style: request, pk, obj; old-style: pk).
            # The fetch is scoped by tenant + get_queryset, so None means the PK
            # is out of this admin's scope (or already gone) — 404 rather than
            # issue a DELETE that could reach an out-of-scope row.
            # bounded: _parse_pk already turned the path segment into an int and
            # answered anything else with a 404, so this re-cast is a no-op
            delete_obj = await self._get_row(config, int(pk), request=request)
            if delete_obj is None:
                # error-contract: HTML admin surface — a browser panel, not an API
                return Response.html("Not found", status=404)
            for hook in config.delete_hooks:
                if _hook_param_count(hook) >= 3:
                    await hook(request, int(pk), delete_obj)
                else:
                    await hook(int(pk))

            writer = config.authority_writer
            if writer is not None and writer.delete is not None:
                try:
                    # pk is the int _parse_pk made of the path segment.
                    await writer.delete(request, pk, delete_obj)
                except _FORM_REFUSALS as exc:
                    return Response.error(_refusal_status(exc), _refusal_message(exc))
            else:
                await self._delete_row(config, pk, request=request)

            # Audit log
            await self._audit_log("delete", config, pk, str(pk), request=request)

            # Post-delete hook
            if config.on_delete is not None:
                # bounded: pk was an int before this handler's first statement
                await config.on_delete(request, int(pk))

            return self._post_save_redirect(
                config, request, pk, "delete", f"{config.name}+deleted+successfully"
            )

        return delete_handler

    # ── Helpers ───────────────────────────────────────────────────────────

    def _get_db(self):
        """Get the database connection from the app."""
        db = self.app._db
        if db is None:
            db = _get_db_fallback()
        return db

    # ── Tenant-aware query helpers ────────────────────────────────────────
    # All single-record admin queries go through these three methods.
    # Tenant filtering is applied automatically when the model uses TenantMixin.

    async def _query_scoped(
        self, model_class, sql_template: str, params: list[object]
    ) -> list:
        """Execute a SELECT with tenant filtering. sql_template should have a {tenant} placeholder.

        For admin queries that need tenant + other WHERE conditions.
        """
        db = self._get_db()
        conds: list[str] = []
        t_params: list[object] = []
        inject_tenant_condition(model_class, conds, t_params)
        tenant_clause = f" AND {conds[0]}" if conds else ""
        all_params = list(params) + t_params
        return await db.query(
            sql_template.replace("{tenant}", tenant_clause), *all_params
        )

    async def _get_row(
        self, config_or_model, pk, request=None, *, for_update: bool = False
    ) -> dict | None:
        """SELECT a single row by PK, scoped to current tenant + get_queryset.

        config_or_model: ModelConfig or Model class directly (for inlines).
        request: if provided and config has get_queryset, applies dynamic filtering.
        Only the rows the model itself reads (``_live_row_conditions``).
        for_update: lock the row for the enclosing transaction — the write
        that follows is made through the model, keyed by the row's primary
        key, and the lock keeps the row in this scope until it lands.
        """
        db = self._get_db()
        config = config_or_model if isinstance(config_or_model, ModelConfig) else None
        model_class = config.model_class if config else config_or_model
        meta = model_class._meta
        params: list[object] = [int(pk)]
        tsuf = tenant_where_suffix(model_class, params)
        for condition in _live_row_conditions(model_class):
            tsuf += f" AND {condition}"
        # Apply get_queryset filter to single-row fetch (prevent accessing out-of-scope rows)
        if (
            config is not None
            and config.get_queryset is not None
            and request is not None
        ):
            qs_filter = await config.get_queryset(request)
            if qs_filter is not None:
                for col, val in qs_filter.items():
                    if col in meta.column_names:
                        params.append(val)
                        tsuf += f" AND {col} = ${len(params)}"
        lock = " FOR UPDATE" if for_update else ""
        return await db.query_one(
            f"SELECT * FROM {meta.table} WHERE {meta.pk_field} = $1{tsuf}{lock}",
            *params,
        )

    async def _get_queryset_suffix(self, config_or_model, meta, request, params) -> str:
        """Build the get_queryset WHERE suffix, appending bind params in place.

        Mirrors the row-scoping applied by _get_row so mutations (UPDATE/DELETE)
        can't touch PKs outside an admin's get_queryset scope. Returns "" when
        no config/get_queryset/request is available (e.g. inline model classes).
        """
        config = config_or_model if isinstance(config_or_model, ModelConfig) else None
        if config is None or config.get_queryset is None or request is None:
            return ""
        qs_filter = await config.get_queryset(request)
        if qs_filter is None:
            return ""
        suffix = ""
        for col, val in qs_filter.items():
            if col in meta.column_names:
                params.append(val)
                suffix += f" AND {col} = ${len(params)}"
        return suffix

    async def _delete_row(self, config_or_model, pk, request=None) -> None:
        """Delete a single row by PK, scoped to current tenant + get_queryset,
        through the model.

        The row is read and locked in this admin's scope, then deleted by the
        model's own ``delete()`` — so ``pre_delete``/``post_delete`` fire (the
        query cache forgets it), a ``SoftDeleteMixin`` model marks the row
        instead of removing it, and a versioned one keeps the version it
        replaces. A row outside the scope is left alone.
        """
        db = self._get_db()
        model_class = (
            config_or_model.model_class
            if isinstance(config_or_model, ModelConfig)
            else config_or_model
        )
        async with db.transaction():
            row = await self._get_row(config_or_model, pk, request, for_update=True)
            if row is None:
                return
            await model_class.from_record(row).delete(db=db)

    async def _update_row(
        self, config_or_model, pk, values: dict[str, object], request=None
    ) -> None:
        """UPDATE a single row by PK, scoped to current tenant + get_queryset."""
        db = self._get_db()
        model_class = (
            config_or_model.model_class
            if isinstance(config_or_model, ModelConfig)
            else config_or_model
        )
        meta = model_class._meta
        # Tenant ownership: the SET clause is built straight from the submitted
        # form values, so a forged tenant_id field would MOVE the row into
        # another tenant — the WHERE clause below only proves the row started in
        # the active one. Force the column back onto the active tenant, the same
        # authority the save-as-new INSERT applies to its own column list.
        _force_tenant_column(model_class, values)
        values = _validated_row(model_class, values)
        update_cols = [k for k in values if k != meta.pk_field]
        if not update_cols:
            # Every column the form carried was read-only (or owned by a write
            # authority): there is nothing to write.
            return
        # The row is read and locked in this admin's scope, the form's values
        # are set on the model instance, and the model saves the columns the
        # form wrote: the validation engine, custom-field storage, signals
        # (the query cache forgets the row), TimestampMixin's updated_at and a
        # versioned model's version history all apply, as they do for every
        # other writer. A row outside the scope is left alone.
        async with db.transaction():
            row = await self._get_row(config_or_model, pk, request, for_update=True)
            if row is None:
                return
            instance = model_class.from_record(row)
            # The operator's form is written onto the row through the route the
            # framework owns, so a model whose instances refuse a caller's
            # assignment (frozen) is still editable as a row, as it always was.
            store = owned_store(model_class)
            for col in update_cols:
                # dynamic-attr: the form's columns, each a field the model declares, named at runtime
                store(instance, col, values[col])
            if issubclass(model_class, VersionedMixin):
                # A versioned save writes the whole new version; it takes no
                # column list.
                await instance.save(db=db)
            else:
                await instance.save(db=db, update_fields=update_cols)

    async def _resolve_fk_display_values(self, config, values):
        """Batch-resolve FK fields: display strings + select options.

        Returns (fk_display_cache, fk_choices) where:
        - fk_display_cache: {fk_table: {pk: "name #pk"}} for current values
        - fk_choices: {fk_table: [(pk, "name #pk"), ...]} for <select> options
        """
        fk_tables: set[str] = set()
        for af in config.form_fields:
            if af.foreign_key:
                fk_tables.add(af.foreign_key)

        fk_display_cache: dict[str, dict[int, str]] = {}
        fk_choices: dict[str, list[tuple[int, str]]] = {}
        if not fk_tables:
            return fk_display_cache, fk_choices

        db = self._get_db()
        display_col_cache = config._fk_display_col_cache
        now = _time.monotonic()
        for fk_table in fk_tables:
            # Short-TTL cache: the LIMIT 201 scan + option build is identical
            # across renders, so serve a recent copy and skip the query. Copy the
            # cached dict before augmenting with per-request form values below.
            cached = self._fk_display_values_cache.get(fk_table)
            if cached is not None and cached[0] > now:
                fk_display_cache[fk_table] = dict(cached[1])
                fk_choices[fk_table] = cached[2]
                continue

            # Resolve display column (cached across requests)
            display_col = display_col_cache.get(fk_table)
            if display_col is None:
                probe = await probe_label_column(
                    db,
                    validate_identifier(
                        fk_table, kind="table", source="admin FK choices"
                    ),
                    _LABEL_CANDIDATES,
                    "id",
                    require_row=True,
                    require_text=True,
                )
                display_col = probe.column
                if probe.stable:
                    display_col_cache[fk_table] = display_col

            # Load rows for <select> dropdown (up to 201 to detect overflow)
            safe_table = validate_identifier(
                fk_table, kind="table", source="admin FK choices"
            )
            safe_col = validate_identifier(
                display_col, kind="column", source="admin FK choices"
            )
            fk_rows = await db.query(
                f"SELECT id, {safe_col} FROM {safe_table} ORDER BY {safe_col} LIMIT 201"
            )
            cache: dict[int, str] = {}
            choices: list[tuple[str, str]] = []
            truncated = len(fk_rows) > 200
            for fr in fk_rows[:200]:
                pk = fr["id"] if isinstance(fr, dict) else fr[0]
                name = fr[display_col] if isinstance(fr, dict) else fr[1]
                label = f"{name} #{pk}"
                cache[pk] = label
                choices.append((str(pk), label))
            if truncated:
                # Too many rows for a <select> — use autocomplete search instead
                choices = []
            self._fk_display_values_cache[fk_table] = (
                now + _FK_DISPLAY_VALUES_TTL,
                cache,
                choices,
            )
            # Hand out a copy so the per-request augmentation below never
            # pollutes the shared cached dict.
            fk_display_cache[fk_table] = dict(cache)
            fk_choices[fk_table] = choices

        # Ensure current form values are in the display cache even if they
        # weren't in the first 200 rows (e.g., editing a record that references
        # row #500 in a large FK table).
        for af in config.form_fields:
            if not af.foreign_key:
                continue
            val = values.get(af.name, af.default)
            if not val or val == "":
                continue
            try:
                pk_int = int(val)
            except ValueError, TypeError:
                continue
            table_cache = fk_display_cache.get(af.foreign_key, {})
            if pk_int not in table_cache:
                safe_fk = validate_identifier(
                    af.foreign_key, kind="table", source="admin FK choices"
                )
                dc = display_col_cache.get(af.foreign_key, "id")
                safe_dc = validate_identifier(
                    dc, kind="column", source="admin FK choices"
                )
                row = await db.query_one(
                    f"SELECT id, {safe_dc} FROM {safe_fk} WHERE id = $1",
                    pk_int,
                )
                if row:
                    rpk = row["id"] if isinstance(row, dict) else row[0]
                    # BUG FIX: index dict rows by THIS table's display column
                    # (dc), not the loop-leftover `display_col` from the FK-table
                    # loop above — that produced KeyError / wrong labels when FK
                    # tables had different display columns.
                    rname = row[dc] if isinstance(row, dict) else row[1]
                    table_cache[rpk] = f"{rname} #{rpk}"

        return fk_display_cache, fk_choices

    def _effective_readonly(self, config, request=None, obj=None) -> set[str]:
        """Which columns this form shows but must not write.

        The static list plus whatever ``get_readonly_fields`` adds for this
        request. Both the renderer and the save path read it: a readonly field
        is rendered as text with no input, so the browser posts nothing for it,
        and a save path that did not know it was readonly wrote the resulting
        absence as NULL — quietly emptying the column the form was showing.
        """
        readonly = set(config.readonly_fields)
        if config.get_readonly_fields is not None and request is not None:
            dynamic = config.get_readonly_fields(request, obj)
            if dynamic:
                readonly.update(dynamic)
        return readonly

    def _build_form_fields(
        self, config, values, fk_display_cache=None, fk_choices=None
    ):
        """Build form field dicts for template rendering.

        Applies formfield_overrides from config to override widget types and attrs.
        Pass fk_display_cache/fk_choices from _resolve_fk_display_values() to
        render FK fields as <select> dropdowns with human-readable labels.
        """
        if fk_display_cache is None:
            fk_display_cache = {}
        if fk_choices is None:
            fk_choices = {}
        overrides = config.formfield_overrides
        form_fields = []
        for af in config.form_fields:
            val = values.get(af.name, af.default)
            if val is None:
                val = ""

            # Apply formfield_overrides: match by Python type
            widget = af.widget
            attrs = dict(af.attrs)
            if af.python_type in overrides:
                override = overrides[af.python_type]
                if "widget" in override:
                    widget = override["widget"]
                if "attrs" in override:
                    attrs.update(override["attrs"])

            if widget == "checkbox":
                val = bool(val) if val != "" else False
            elif widget == "json":
                val = _json_field_text(val, af.python_type)

            help_text = ""
            if af.foreign_key:
                help_text = f"Foreign key → {af.foreign_key}"
            if attrs.get("maxlength"):
                help_text += f" (max {attrs['maxlength']} chars)"

            # For FK fields, resolve display value + choices from batch cache
            display_value = ""
            fk_field_choices = []
            if af.foreign_key:
                if val and val != "":
                    display_value = fk_display_cache.get(af.foreign_key, {}).get(
                        int(val), str(val)
                    )
                # Use <select> dropdown with preloaded choices
                fk_field_choices = fk_choices.get(af.foreign_key, [])
                if fk_field_choices:
                    widget = "select"

            # raw_id_fields: suppress FK select, show plain number input
            is_raw_id = af.name in config.raw_id_fields
            if is_raw_id and af.foreign_key:
                widget = "number"
                fk_field_choices = []
            # radio_fields: render select/choice as radio buttons
            radio_layout = config.radio_fields.get(af.name)

            form_fields.append(
                {
                    "name": af.name,
                    "label": af.label,
                    "widget": widget,
                    "value": str(val) if af.foreign_key and val else val,
                    "required": af.required,
                    "is_readonly": af.is_readonly,
                    "attrs": attrs,
                    "choices": fk_field_choices or (af.choices or []),
                    "help": help_text,
                    "foreign_key": af.foreign_key if not is_raw_id else None,
                    "display_value": display_value,
                    "radio_layout": radio_layout,
                }
            )
        return form_fields

    def _build_form_field_groups(
        self,
        config,
        values,
        request=None,
        obj=None,
        fk_display_cache=None,
        fk_choices=None,
    ):
        """Build form field groups organized by fieldsets for template rendering.

        request/obj: when provided, enables dynamic hooks:
        - get_readonly_fields(request, obj) → extra readonly fields
        - get_fieldsets(request, obj) → override static fieldsets

        fk_display_cache/fk_choices: pre-resolved FK display values and
        select options from _resolve_fk_display_values().
        """
        all_fields = self._build_form_fields(
            config, values, fk_display_cache=fk_display_cache, fk_choices=fk_choices
        )
        field_map = {f["name"]: f for f in all_fields}

        readonly_set = self._effective_readonly(config, request, obj)

        # Use dynamic fieldsets if available, else static
        fieldsets = config.fieldsets
        if config.get_fieldsets is not None and request is not None:
            dynamic_fs = config.get_fieldsets(request, obj)
            if dynamic_fs is not None:
                fieldsets = dynamic_fs

        if not fieldsets:
            # Apply readonly to ungrouped fields
            for f in all_fields:
                if f["name"] in readonly_set:
                    f["is_readonly"] = True
            return [
                {"title": None, "fields": all_fields, "classes": [], "description": ""}
            ]

        groups = []
        used = set()
        for fs in fieldsets:
            group_fields = []
            for fname in fs.fields:
                if fname in field_map:
                    fdict = field_map[fname]
                    if fname in readonly_set:
                        fdict = dict(fdict, is_readonly=True)
                    group_fields.append(fdict)
                    used.add(fname)
            groups.append(
                {
                    "title": fs.title,
                    "fields": group_fields,
                    "classes": fs.classes,
                    "description": fs.description,
                }
            )

        # Include any fields not covered by fieldsets
        remaining = [f for f in all_fields if f["name"] not in used]
        if remaining:
            groups.append(
                {
                    "title": "Other",
                    "fields": remaining,
                    "classes": [],
                    "description": "",
                }
            )

        return groups

    def _parse_form_data(self, config, form_data, readonly=frozenset()):
        """Parse and validate form data. Returns (values_dict, error_string).

        ``readonly`` names the columns the form rendered as text rather than as
        inputs. They are LEFT OUT of the result entirely: the browser posted
        nothing for them, and treating that absence as an empty submission
        wrote NULL over whatever the column held — so a form that displayed a
        value read-only was the thing that destroyed it.
        """
        values = {}
        for af in config.form_fields:
            if af.is_auto:
                continue
            if af.name in readonly:
                continue

            raw = form_data.get(af.name)
            # request.form() yields dict[str, list[str]] because a form body may
            # repeat a key. Every admin form field is single-valued, so collapse
            # to the last submitted value (later inputs win, as browsers do).
            # Without this a str field stores its own list repr and every
            # non-str field fails coercion outright.
            if isinstance(raw, list):
                raw = raw[-1] if raw else None

            # Checkbox: missing means False
            if af.widget == "checkbox":
                values[af.name] = raw is not None and raw != ""
                continue

            # Required check
            if af.required and (raw is None or raw == ""):
                return {}, f"{af.label} is required"

            # Skip empty non-required
            if raw is None or raw == "":
                if af.default is not None and af.default is not _MISSING:
                    values[af.name] = af.default
                else:
                    values[af.name] = None
                continue

            # Type coercion
            try:
                values[af.name] = _coerce_value(raw, af.python_type)
            except (ValueError, TypeError) as e:
                return {}, f"Invalid value for {af.label}: {e}"

        # The model's own validators decide what the form may save — the same
        # check save() and every ORM write run — and a refusal is shown on the
        # form, naming each field, instead of reaching the database.
        try:
            values = _validated_row(config.model_class, values)
        except ValidationErrors as exc:
            labels = {af.name: af.label for af in config.form_fields}
            return {}, "; ".join(
                f"{labels.get(failure.field, failure.field)}: {failure.message}"
                for failure in exc.errors
            )
        return values, ""
