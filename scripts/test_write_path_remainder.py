"""The write path's remaining holes: each value is refused where it is declared, each writer does what its row needs.

What was wrong, and what each section proves against real tables in this
file's own schema:

* A locking read was routed like any read. ``QuerySet._get_db`` sent a
  ``select_for_update()`` to the router's READ database, so with a replica
  configured the lock was taken on a copy nobody writes (PostgreSQL refuses
  ``FOR UPDATE`` on a hot standby outright). Proven: the locking queryset
  resolves to the primary, the plain read to the replica.

* ``VersionedMixin`` held "one current version per entity" but not "version
  N of an entity is one row". Proven: the ``(entity_id, version)`` unique
  index exists and refuses a second row claiming a version that exists.

* ``RateLimitRule`` took any method string and any window, quota and cost: a
  window of 0 seconds counts nothing (the limit is off), a negative cost
  refunds the caller, ``"get"`` never matches. Proven: the model refuses each
  by name, and the derived CHECK refuses them for raw SQL too.

* ``FieldPermission.access`` was free text, and ``set_field_access`` stored
  ``"Hidden"`` as a level nothing ranks. Proven: the model and the writer
  refuse a non-member by name; the admin's select is the enum.

* ``has_status(category, status)`` ignored the category: a status name two
  categories share answered for both. Proven: it answers for its category.

* ``User.set_password`` and the admin's new-password field took any password
  the validators refuse. Proven: both refuse a weak one and keep the hash.

* The set-based ``update()`` did not move ``updated_at`` and a ``loaddata``
  rewrite did not either. Proven: both move it; naming it keeps it.

* A ``list[str]`` item was not refused the control characters a ``str`` field
  refuses, in either engine — a NUL item reached the database as a 500.
  Proven: the Python closure and the compiled model refuse it by index, and a
  model save refuses it before the database sees it.

* The REST bulk update and delete fetched each row with a bare filter: no
  public-ID decoding, no object permissions (a caller could update or delete
  another owner's rows), no write field permissions, and create/update
  answered with raw keys and fields the caller may not read. Proven: a
  foreign row is refused per item and left untouched; a readonly field is not
  written by a bulk update or create; the answers hide a hidden field.

* The admin's built-in bulk delete ran without a transaction or an audit line;
  "save as new" ran the save hooks as an EDIT of the original row. Proven: a
  refusal half-way leaves every row; a full run writes one audit line per row;
  a save-as hook is told it is an add.

* A flash message was spent by any request that passed the middleware — an
  XHR, a redirect — and the pending list had no bound. Proven: only a page
  spends them, a message added during the request survives, the list is
  bounded.

* SC1 (CSS injection through a theme colour) was closed earlier; a guard case
  keeps it closed.

Peak RSS from the run JSON: 164 MB (the interpreter and the native module; the
file writes a few dozen rows).

Run: uv run hyper-test write_path_remainder
"""

# hyper-test: db_isolated

import asyncio
import json

from hyperdjango import HyperApp
from hyperdjango.admin import HyperAdmin
from hyperdjango.admin.fields import AdminWriteRefused, _introspect_model
from hyperdjango.auth.password_change import ChosenPassword
from hyperdjango.auth.permissions import PermissionChecker, registered_rule_types
from hyperdjango.auth.user import (
    FieldAccess,
    FieldPermission,
    User,
    ensure_rbac_tables,
)
from hyperdjango.auth.validators import PasswordValidationError
from hyperdjango.database import Database, set_db
from hyperdjango.db.pgzig_connection import DatabaseError
from hyperdjango.expressions import F
from hyperdjango.fixtures import loaddata
from hyperdjango.messages import (
    MAX_PENDING_MESSAGES,
    MessageMiddleware,
    get_messages,
    success,
)
from hyperdjango.mixins import TimestampMixin, VersionedMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.multi_db import (
    ConnectionManager,
    PrimaryReplicaRouter,
    get_connections,
    set_connections,
)
from hyperdjango.ratelimit import RateLimitRule, RuleMethod
from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.rest import (
    BasePermission,
    BulkModelViewSet,
    ModelSerializer,
)
from hyperdjango.site_config import ThemeColors
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.timeline import (
    StatusEvent,
    StatusTimelineMixin,
    TimelineManager,
    set_timeline,
)
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core.model import _build_validator
from hyperdjango.validation.core.validator import ValidationError, ValidationErrors

DB_URL = isolated_database_url()


# ── Models ────────────────────────────────────────────────────────────────


class WprVer(VersionedMixin, TimestampMixin, Model):
    class Meta:
        table = "wpr_ver"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(default="")


class WprRow(TimestampMixin, Model):
    class Meta:
        table = "wpr_rows"

    id: int = Field(primary_key=True, auto=True)
    label: str = Field(default="")
    hits: int = Field(default=0)
    owner: str = Field(default="")
    secret: str = Field(default="")


class WprTagged(TimestampMixin, Model):
    class Meta:
        table = "wpr_tagged"

    id: int = Field(primary_key=True, auto=True)
    tags: list[str] = Field(default_factory=list)


class WprTags(BaseModel):
    tags: list[str]


class WprTimelined(StatusTimelineMixin, TimestampMixin):
    class Meta:
        table = "wpr_timelined"

    class TimelineConfig:
        entity_type = "wpr_timelined"
        categories = {
            "billing": ["active", "past_due"],
            "moderation": ["active", "banned"],
        }

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(default="")


def _refused_by(exc: BaseException, field: str) -> bool:
    """Whether a ValidationErrors names ``field`` among its refusals."""
    return isinstance(exc, ValidationErrors) and any(
        e.field == field for e in exc.errors
    )


async def _raises(coro) -> BaseException | None:
    try:
        await coro
    except (ValidationErrors, ValidationError, ValueError, DatabaseError) as exc:
        return exc
    return None


def _build(fn):
    try:
        fn()
    except (ValidationErrors, ValidationError, ValueError) as exc:
        return exc
    return None


# ── 1. A locking read goes to the primary ────────────────────────────────


async def test_locking_read_routes_to_primary(db: Database) -> None:
    print("\n=== select_for_update routes to the primary ===")
    previous = get_connections()
    cm = ConnectionManager()
    await cm.configure({"default": DB_URL, "replica": DB_URL})
    cm.router = PrimaryReplicaRouter(replica="replica", primary="default")
    set_connections(cm)
    try:
        primary = cm["default"]
        replica = cm["replica"]
        check("the two aliases are two connections", primary is not replica)
        plain = WprRow.objects.filter(id=1)._get_db()
        locking = WprRow.objects.filter(id=1).select_for_update()._get_db()
        check("a plain read goes to the replica", plain is replica)
        check("a locking read goes to the primary", locking is primary)
        check(
            "an explicit using() still wins",
            WprRow.objects.using(replica).select_for_update()._get_db() is replica,
        )
    finally:
        await cm.close_all()
        set_connections(previous)
        # configure() made its "default" the global database; it is closed now.
        set_db(db)


# ── 2. Versioned: version N of an entity is one row ───────────────────────


async def test_versioned_version_is_unique(db: Database) -> None:
    print("\n=== VersionedMixin (entity_id, version) is unique ===")
    await create_table_for_model(WprVer, db=db, drop=True)
    names = {
        row["indexname"]: row["indexdef"]
        for row in await db.query(
            "SELECT indexname, indexdef FROM pg_indexes "
            "WHERE tablename = 'wpr_ver' AND schemaname = current_schema()"
        )
    }
    unique_pair = [
        d
        for d in names.values()
        if "UNIQUE" in d and "entity_id" in d and "version" in d and "WHERE" not in d
    ]
    check("the table carries UNIQUE (entity_id, version)", len(unique_pair) == 1, names)

    row = WprVer(title="v1")
    await row.save()
    row.title = "v2"
    await row.save()
    history = await row.get_history()
    check(
        "two saves leave versions 1 and 2",
        [h.version for h in history] == [1, 2],
        [h.version for h in history],
    )
    refused = await _raises(
        db.execute(
            "INSERT INTO wpr_ver (title, version, is_current, entity_id) "
            "VALUES ('forged', 1, FALSE, $1)",
            row.entity_id,
        )
    )
    check(
        "a second row claiming version 1 is refused by the database",
        isinstance(refused, DatabaseError) and refused.sqlstate == "23505",
        repr(refused),
    )


# ── 3. RateLimitRule ──────────────────────────────────────────────────────


async def test_rate_limit_rule_bounds(db: Database) -> None:
    print("\n=== RateLimitRule: method is an enum, window/quota/cost >= 1 ===")
    await create_table_for_model(RateLimitRule, db=db, drop=True)
    for field_name, value in (
        ("window_seconds", 0),
        ("max_requests", 0),
        ("cost", -1),
        ("method", "get"),
        ("method", "FETCH"),
        ("name", ""),
    ):
        exc = _build(lambda f=field_name, v=value: RateLimitRule(**{"name": "r", f: v}))
        check(
            f"RateLimitRule({field_name}={value!r}) is refused by name",
            _refused_by(exc, field_name),
            repr(exc),
        )
    ok = RateLimitRule(name="reports", method="POST", window_seconds=60, cost=5)
    check("a valid rule is built", ok.method is RuleMethod.POST)
    await ok.save()
    stored = await db.query_one(
        "SELECT method FROM hyper_rate_limit_rules WHERE id = $1", ok.id
    )
    check("the method is stored as its value", stored["method"] == "POST", stored)

    for column, value in (("window_seconds", 0), ("cost", -3), ("method", "get")):
        values = {"window_seconds": 60, "cost": 1, "method": "*"}
        values[column] = value
        exc = await _raises(
            db.execute(
                "INSERT INTO hyper_rate_limit_rules "
                "(name, path_pattern, method, tier, max_requests, window_seconds, "
                "cost, priority, is_active) "
                "VALUES ('raw', '*', $1, '*', 10, $2, $3, 0, TRUE)",
                values["method"],
                values["window_seconds"],
                values["cost"],
            )
        )
        check(
            f"a raw INSERT with {column}={value!r} is refused by the CHECK",
            isinstance(exc, DatabaseError) and exc.sqlstate == "23514",
            repr(exc),
        )
    method_field = next(
        f for f in _introspect_model(RateLimitRule) if f.name == "method"
    )
    check(
        "the admin's method select is the enum",
        [value for value, _ in method_field.choices or []]
        == [m.value for m in RuleMethod],
        method_field.choices,
    )


# ── 4. FieldPermission.access ─────────────────────────────────────────────


async def test_field_access_enum(db: Database) -> None:
    print("\n=== FieldPermission.access is FieldAccess ===")
    exc = _build(
        lambda: FieldPermission(model_name="m", field_name="f", access="Hidden")
    )
    check("FieldPermission(access='Hidden') is refused", _refused_by(exc, "access"))
    checker = PermissionChecker(db)
    group = await checker.ensure_group("wpr-readers")
    exc = await _raises(
        checker.set_field_access("wpr_doc", "salary", "Hidden", group_id=group.id)
    )
    check(
        "set_field_access('Hidden') is refused by name",
        isinstance(exc, ValueError) and "Hidden" in str(exc),
        repr(exc),
    )
    rows = await db.query(
        "SELECT access FROM hyper_field_permissions WHERE model_name = 'wpr_doc'"
    )
    check("nothing was written for the refused level", rows == [], rows)
    await checker.set_field_access(
        "wpr_doc", "salary", FieldAccess.READONLY, group_id=group.id
    )
    rows = await db.query(
        "SELECT access FROM hyper_field_permissions WHERE model_name = 'wpr_doc'"
    )
    check(
        "a member is stored as its value",
        [r["access"] for r in rows] == ["readonly"],
        rows,
    )
    access_field = next(
        f for f in _introspect_model(FieldPermission) if f.name == "access"
    )
    check(
        "the admin's access select is the enum",
        [v for v, _ in access_field.choices or []] == [m.value for m in FieldAccess],
        access_field.choices,
    )
    check(
        "rule types are the registry's, built-ins included",
        {"is_owner", "time_window", "ip_range", "field_match", "custom"}
        <= set(registered_rule_types()),
        registered_rule_types(),
    )


# ── 5. has_status answers for its category ────────────────────────────────


async def test_has_status_category(db: Database) -> None:
    print("\n=== has_status is per category ===")
    await create_table_for_model(WprTimelined, db=db, drop=True)
    await create_table_for_model(StatusEvent, db=db, drop=True)
    set_timeline(TimelineManager())
    entity = WprTimelined(name="acct")
    await entity.save()
    await entity.set_status("billing", "active")
    check(
        "billing/active is active",
        await entity.has_status("billing", "active"),
    )
    check(
        "moderation/active is NOT active — it shares only the name",
        not await entity.has_status("moderation", "active"),
    )
    exc = await _raises(entity.set_status("billing", "active", reason="r" * 10_001))
    check(
        "a reason past its bound is refused by name",
        _refused_by(exc, "reason"),
        repr(exc),
    )


# ── 6. Passwords go through the validators ────────────────────────────────


async def test_password_validation() -> None:
    print("\n=== set_password and the admin field validate ===")
    user = User(username="wpr-user", email="w@example.test")
    user.set_password("Plum-Harbor-9481")
    kept = user.password_hash
    try:
        user.set_password("pass123")
        refused = False
    except PasswordValidationError:
        refused = True
    check("set_password refuses a weak password", refused)
    check("and the stored hash is unchanged", user.password_hash == kept)
    try:
        user.set_password("wpr-user-2024")
        similar = False
    except PasswordValidationError:
        similar = True
    check("set_password refuses one too like the username", similar)

    admin = HyperAdmin(HyperApp(), prefix="/wpr-admin", require_auth=False)
    admin.register_auth_models()
    hash_hook = admin._models["users"].save_hooks[0]
    try:
        await hash_hook({"username": "wpr-admin-u", "_new_password": "123456"}, True)
        admin_refused = None
    except AdminWriteRefused as exc:
        admin_refused = exc
    check(
        "the admin's new-password field refuses a weak password as a form refusal",
        admin_refused is not None and admin_refused.status == 400,
        repr(admin_refused),
    )
    values = await hash_hook(
        {"username": "wpr-admin-u", "_new_password": "Quartz-Lantern-9083"}, True
    )
    check(
        "a strong one is hashed",
        isinstance(values.get("_new_password"), ChosenPassword)
        and values["_new_password"].password_hash.startswith("$argon2"),
    )


# ── 7. Set-based writes stamp updated_at ──────────────────────────────────


async def _updated_at(db: Database, row_id: int):
    return await db.query_val("SELECT updated_at FROM wpr_rows WHERE id = $1", row_id)


async def test_set_based_stamps(db: Database) -> None:
    print("\n=== update() and loaddata move updated_at ===")
    await create_table_for_model(WprRow, db=db, drop=True)
    row = WprRow(label="a")
    await row.save()
    first = await _updated_at(db, row.id)
    await WprRow.objects.filter(id=row.id).update(hits=F("hits") + 1)
    second = await _updated_at(db, row.id)
    check("update() moved updated_at", second > first, (first, second))
    await WprRow.objects.filter(id=row.id).update(
        hits=F("hits") + 1, updated_at=F("updated_at")
    )
    third = await _updated_at(db, row.id)
    check("update() naming updated_at keeps it", third == second, (second, third))

    result = await loaddata(
        [{"model": "wpr_rows", "pk": row.id, "fields": {"label": "loaded"}}], db=db
    )
    fourth = await _updated_at(db, row.id)
    check("loaddata rewrote the row", result.updated == 1, result)
    check("loaddata moved updated_at", fourth > third, (third, fourth))


# ── 8. list[str] items refuse control characters ─────────────────────────


async def test_list_items_refuse_controls(db: Database) -> None:
    print("\n=== list[str] items refuse what a str refuses ===")
    closure = _build_validator("tags", list[str], [])
    exc = _build(lambda: closure(["ok", "bad\x00"]))
    check(
        "the Python engine refuses a NUL item by index",
        isinstance(exc, ValidationError) and "Item 1:" in exc.message,
        repr(exc),
    )
    exc = _build(lambda: closure(["ok", "unit\x1fsep"]))
    check(
        "the Python engine refuses a C0 item",
        isinstance(exc, ValidationError) and "U+001F" in exc.message,
        repr(exc),
    )
    check(
        "TAB/LF/CR items are text",
        closure(["a\tb", "c\nd\r"]) == ["a\tb", "c\nd\r"],
    )
    exc = _build(lambda: WprTags(tags=["ok", "bad\x00"]))
    check(
        "the compiled model refuses a NUL item by index",
        isinstance(exc, ValidationErrors)
        and any("Item 1:" in e.message for e in exc.errors),
        repr(exc),
    )
    exc = _build(lambda: WprTags(tags=["\ud800"]))
    check(
        "the compiled model refuses a lone surrogate item",
        isinstance(exc, ValidationErrors)
        and any("surrogate" in e.message for e in exc.errors),
        repr(exc),
    )
    await create_table_for_model(WprTagged, db=db, drop=True)
    exc = _build(lambda: WprTagged(tags=["ok", "nul\x00"]))
    check(
        "a model with a NUL item is refused before the database",
        _refused_by(exc, "tags"),
        repr(exc),
    )


# ── 9. REST bulk writes reach rows through the detail door ───────────────


class WprOwnerOnly(BasePermission):
    async def has_permission(self, request, view) -> bool:
        return True

    async def has_object_permission(self, request, view, obj) -> bool:
        return obj.owner == request.user.username


class WprRowSerializer(ModelSerializer):
    class Meta:
        model = WprRow
        fields = ["id", "label", "hits", "owner", "secret"]


class WprRowViewSet(BulkModelViewSet):
    model = WprRow
    serializer_class = WprRowSerializer
    permission_classes = [WprOwnerOnly]
    field_permissions_model = "wpr_rows"


def _request(method: str, body: object, user: User) -> Request:
    req = Request(method=method, path="/wpr/bulk", headers={})
    req._json = body
    req.user = user
    return req


async def test_rest_bulk_object_permissions(db: Database) -> None:
    print("\n=== REST bulk writes: object + field permissions ===")
    await create_table_for_model(WprRow, db=db, drop=True)
    checker = PermissionChecker(db)
    alice = await checker.create_user("wpr-alice", "Plum-Harbor-9481")
    # alice may not write `secret` and may not see `hits`.
    await checker.set_field_access("wpr_rows", "secret", "readonly", user_id=alice.id)
    await checker.set_field_access("wpr_rows", "hits", "hidden", user_id=alice.id)
    mine = WprRow(label="mine", owner="wpr-alice", secret="s0", hits=3)
    theirs = WprRow(label="theirs", owner="bob")
    await mine.save()
    await theirs.save()

    patch = WprRowViewSet.as_view(actions={"patch": "bulk_update"})
    resp = await patch(
        _request(
            "PATCH",
            [
                {"id": mine.id, "label": "mine-2", "secret": "overwritten"},
                {"id": theirs.id, "label": "stolen"},
            ],
            alice,
        )
    )
    body = json.loads(resp.body)
    check("a mixed bulk update answers 200 (partial)", resp.status == 200, body)
    check(
        "the foreign row is refused as that item",
        body.get("errors", {}).get("1") == {"detail": ["Permission denied."]},
        body,
    )
    stored = await db.query_one(
        "SELECT label, secret FROM wpr_rows WHERE id = $1", theirs.id
    )
    check("the foreign row is untouched", stored["label"] == "theirs", stored)
    stored = await db.query_one(
        "SELECT label, secret FROM wpr_rows WHERE id = $1", mine.id
    )
    check("the caller's own row is updated", stored["label"] == "mine-2", stored)
    check(
        "a readonly field in a bulk item is not written",
        stored["secret"] == "s0",
        stored,
    )
    results = body.get("results") or [{}]
    check(
        "the answer hides a field the caller may not read",
        "hits" not in results[0] and results[0].get("label") == "mine-2",
        results,
    )

    create = WprRowViewSet.as_view(actions={"post": "bulk_create"})
    resp = await create(
        _request("POST", [{"label": "new", "owner": "wpr-alice", "secret": "x"}], alice)
    )
    body = json.loads(resp.body)
    created = await db.query_one("SELECT secret FROM wpr_rows WHERE label = 'new'")
    check("bulk create answers 201", resp.status == 201, body)
    check(
        "a readonly field in a bulk create item is not written",
        created is not None and created["secret"] == "",
        created,
    )
    check(
        "and the created item's answer hides the hidden field",
        isinstance(body, list) and "hits" not in body[0],
        body,
    )

    delete = WprRowViewSet.as_view(actions={"delete": "bulk_destroy"})
    resp = await delete(_request("DELETE", [theirs.id], alice))
    body = json.loads(resp.body)
    check("a bulk delete of a foreign row is refused", resp.status == 400, body)
    left = await db.query_val("SELECT COUNT(*) FROM wpr_rows WHERE id = $1", theirs.id)
    check("and the foreign row still exists", left == 1, left)


# ── 10. Admin: bulk delete is one transaction; save-as is an add ──────────


async def test_admin_bulk_delete_and_save_as(db: Database) -> None:
    print("\n=== admin bulk delete is atomic + audited; save-as runs as add ===")
    await create_table_for_model(WprRow, db=db, drop=True)
    rows = [WprRow(label=f"r{i}") for i in range(3)]
    for r in rows:
        await r.save()
    ids = [r.id for r in rows]

    refuse_on = {"id": ids[1]}

    async def refuse_second(request, pk, obj):
        if pk == refuse_on["id"]:
            raise AdminWriteRefused("row two is kept")

    seen_hooks: list[tuple[bool, object]] = []

    async def record_hook(request, values, is_edit, obj):
        seen_hooks.append((is_edit, obj))
        return values

    admin = HyperAdmin(HyperApp(), prefix="/wpr-admin2", require_auth=False)
    config = admin.register(
        WprRow,
        slug="wpr-rows",
        delete_hooks=[refuse_second],
        save_hooks=[record_hook],
        save_as=True,
    )
    request = Request(method="POST", path="/wpr-admin2/wpr-rows/", headers={})

    message = await admin._builtin_delete_action(config, request, ids)
    remaining = await db.query_val("SELECT COUNT(*) FROM wpr_rows")
    check("a refusal half-way is reported", "nothing was deleted" in message, message)
    check("and no row of the selection was deleted", remaining == 3, remaining)

    refuse_on["id"] = -1
    before_audit = await db.query_val(
        "SELECT COUNT(*) FROM hyper_activity_events WHERE target_type = 'wpr-rows'"
    )
    message = await admin._builtin_delete_action(config, request, ids[:2])
    remaining = await db.query_val("SELECT COUNT(*) FROM wpr_rows")
    after_audit = await db.query_val(
        "SELECT COUNT(*) FROM hyper_activity_events "
        "WHERE target_type = 'wpr-rows' AND verb = 'delete'"
    )
    check("the full run deleted both", remaining == 1, (message, remaining))
    check(
        "one audit line per deleted row",
        after_audit - before_audit == 2,
        (before_audit, after_audit),
    )

    edit = admin._make_edit_handler(config)
    post = Request(
        method="POST",
        path=f"/wpr-admin2/wpr-rows/{ids[2]}/",
        headers={},
        path_params={"id": str(ids[2])},
    )
    post._form = {"label": ["copy"], "hits": ["0"], "_save_as": ["1"]}
    response = await edit(post)
    check("save-as answers with a redirect", response.status == 302, response.status)
    check(
        "the save hook was told it is an add (is_edit False, no stored row)",
        seen_hooks == [(False, None)],
        seen_hooks,
    )
    copies = await db.query_val("SELECT COUNT(*) FROM wpr_rows WHERE label = 'copy'")
    check("the copy exists", copies == 1, copies)


# ── 11. Flash messages ────────────────────────────────────────────────────


class _FlashRequest:
    def __init__(self, headers: dict[str, str]) -> None:
        self.session: dict[str, list[dict[str, object]]] = {}
        self.headers = headers
        self._pending_messages: list[dict[str, object]] = []


async def test_flash_messages() -> None:
    print("\n=== flash messages: spent by a page only, bounded ===")
    middleware = MessageMiddleware()

    xhr = _FlashRequest({"hx-request": "true"})
    success(xhr, "saved")

    async def fragment(request):
        return Response.html("<div>fragment</div>")

    await middleware(xhr, fragment)
    check(
        "an htmx fragment does not spend the message",
        [m["text"] for m in get_messages(xhr, clear=False)] == ["saved"],
    )

    page = _FlashRequest({})
    success(page, "shown")

    async def render_and_add(request):
        success(request, "for the next page")
        return Response.html("<p>page</p>")

    await middleware(page, render_and_add)
    check(
        "a page spends what it was handed and keeps what was added meanwhile",
        [m["text"] for m in get_messages(page, clear=False)] == ["for the next page"],
    )

    redirect = _FlashRequest({})
    success(redirect, "kept")

    async def redirecting(request):
        return Response.redirect("/elsewhere")

    await middleware(redirect, redirecting)
    check(
        "a redirect does not spend the message",
        [m["text"] for m in get_messages(redirect, clear=False)] == ["kept"],
    )

    flood = _FlashRequest({})
    for i in range(MAX_PENDING_MESSAGES + 7):
        success(flood, f"m{i}")
    pending = get_messages(flood, clear=False)
    check(
        "the pending list is bounded, newest kept",
        len(pending) == MAX_PENDING_MESSAGES
        and pending[-1]["text"] == f"m{MAX_PENDING_MESSAGES + 6}",
        len(pending),
    )


# ── 12. Guard: a theme colour cannot write CSS rules ──────────────────────


def test_theme_colour_guard() -> None:
    print("\n=== guard: theme colours stay colours ===")
    exc = _build(lambda: ThemeColors(primary="rgb(0;} body{display:none}"))
    check("a colour that closes the block is refused", exc is not None, repr(exc))


# ── Runner ────────────────────────────────────────────────────────────────


async def run() -> bool:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    try:
        await ensure_rbac_tables(db=db)
        await test_locking_read_routes_to_primary(db)
        await test_versioned_version_is_unique(db)
        await test_rate_limit_rule_bounds(db)
        await test_field_access_enum(db)
        await test_has_status_category(db)
        await test_password_validation()
        await test_set_based_stamps(db)
        await test_list_items_refuse_controls(db)
        await test_rest_bulk_object_permissions(db)
        await test_admin_bulk_delete_and_save_as(db)
        await test_flash_messages()
        test_theme_colour_guard()
    finally:
        await db.disconnect()
    return finish()


def main() -> bool:
    return asyncio.run(run())


if __name__ == "__main__":
    run_main(main)
