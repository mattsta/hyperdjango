# hyper-test: db_isolated
"""Every generic writer refuses a table that declares one writer.

What was wrong. The RBAC tables, the audit trails, the status timeline, the
meter accounts and aggregates, the charge ledger and the organization tables
each have exactly one correct writer — a service that audits, raises the policy
generation, ends sessions, checks seats or closes the previous interval — and
nothing in the framework said so. Every generic writer it ships was therefore
a second writer: ``Model.objects.filter(...).update/delete()``,
``bulk_create``/``bulk_update``, ``loaddata``, a REST ``ModelViewSet`` and the
admin's forms all wrote those rows directly. A second writer does not fail; it
writes a row that is well-formed and wrong (a superuser grant nobody audited, a
ban in a category the entity does not have). The only primitive was the
admin's per-registration ``read_only=``, applied to the organization tables.

What the fix is. ``Meta.write_authority`` names the table's writer (dotted
path, a tuple of them, or a column-scoped ``WriteAuthority``), validated when
the class is built. The manager's set-based verbs refuse a declaring model by
name unless the queryset is the authority's own (``authority_objects``); a
column-scoped declarer (``User``'s privilege flags) refuses only a write that
touches an owned column. ``loaddata`` refuses a declaring table unless told
``bypass_write_authority=True``. A ``ModelViewSet`` over a whole-table declarer
is refused at class creation unless it overrides each write hook it mixes in.
HyperAdmin derives ``read_only`` for a whole-table declarer registered without
an authority writer. The timeline manager checks category and status against
the declared registry.

What this proves, against a real database: each refusal names the model, the
verb and the authority, and the rows are byte-identical afterwards; the
authority's own handle and verbs still write; the column-scoped form lets the
ordinary columns through and refuses the owned ones; a bypassed ``loaddata``
writes; the class-creation refusals fire (and the routed viewset is accepted);
the admin derivation happens; the timeline refuses an undeclared status.

Run: uv run hyper-test write_authority
"""

import asyncio

from hyperdjango.admin import HyperAdmin
from hyperdjango.admin.fields import InlineConfig
from hyperdjango.app import HyperApp
from hyperdjango.audit import ActivityEvent
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import (
    Group,
    ObjectPermission,
    User,
    UserGroup,
    drop_rbac_tables,
    ensure_rbac_tables,
)
from hyperdjango.database import Database, set_db
from hyperdjango.fixtures import loaddata
from hyperdjango.forms import ModelForm
from hyperdjango.generations import AuthGeneration
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.rest import (
    ModelSerializer,
    ModelViewSet,
    ReadOnlyModelViewSet,
)
from hyperdjango.serializers import SerializerField
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.timeline import (
    StatusEvent,
    TimelineManager,
    register_timeline_entity,
)
from hyperdjango.views import CreateView, UpdateView
from hyperdjango.write_authority import (
    WriteAuthority,
    WriteAuthorityError,
    authority_objects,
)

DB_URL = isolated_database_url()

CHECKER = "hyperdjango.auth.permissions.PermissionChecker"


def refused(label: str, exc: BaseException | None, *names: str) -> None:
    """A WriteAuthorityError whose message names every one of ``names``."""
    message = str(exc) if exc is not None else ""
    check(
        label,
        isinstance(exc, WriteAuthorityError) and all(n in message for n in names),
        f"{type(exc).__name__ if exc else None}: {message}",
    )


async def raised(coro) -> BaseException | None:
    try:
        await coro
    # blind-except: the detector inspects whatever was raised and asserts on it
    except Exception as exc:
        return exc
    return None


def raised_sync(fn) -> BaseException | None:
    try:
        fn()
    # blind-except: the detector inspects whatever was raised and asserts on it
    except Exception as exc:
        return exc
    return None


def declaration_checks() -> None:
    print("\n── the declaration is validated when the class is built ──")

    def bad_path() -> None:
        class BadPath(TimestampMixin, Model):
            class Meta:
                table = "wa_bad_path"
                write_authority = "NotADottedPath"

            id: int = Field(primary_key=True, auto=True)

    exc = raised_sync(bad_path)
    check(
        "a service that is not a dotted path is refused",
        isinstance(exc, TypeError) and "dotted path" in str(exc),
        repr(exc),
    )

    def unknown_column() -> None:
        class UnknownColumn(TimestampMixin, Model):
            class Meta:
                table = "wa_unknown_column"
                write_authority = WriteAuthority(
                    services=(CHECKER,), columns=frozenset({"nope"})
                )

            id: int = Field(primary_key=True, auto=True)

    exc = raised_sync(unknown_column)
    check(
        "an owned column the table does not have is refused",
        isinstance(exc, TypeError) and "nope" in str(exc),
        repr(exc),
    )

    def assignable_column() -> None:
        class Assignable(TimestampMixin, Model):
            class Meta:
                table = "wa_assignable"
                write_authority = WriteAuthority(
                    services=(CHECKER,), columns=frozenset({"flag"})
                )

            id: int = Field(primary_key=True, auto=True)
            flag: bool = Field(default=False)

    exc = raised_sync(assignable_column)
    check(
        "an owned column a serializer could assign (editable=True) is refused",
        isinstance(exc, TypeError) and "editable=False" in str(exc),
        repr(exc),
    )

    def proxy_redeclares() -> None:
        class ProxyGroup(Group):
            class Meta:
                proxy = True
                write_authority = "some.other.Service"

    exc = raised_sync(proxy_redeclares)
    check(
        "a proxy cannot re-declare its table's authority",
        isinstance(exc, TypeError) and "write_authority" in str(exc),
        repr(exc),
    )
    check(
        "User's privilege flags and password hash are its authorities' columns",
        User._meta.write_authority.columns
        == frozenset({"is_staff", "is_superuser", "is_active", "password_hash"}),
        str(User._meta.write_authority),
    )

    exc = raised_sync(lambda: authority_objects(UserGroup, TimelineManager))
    refused("a service the model does not declare gets no handle", exc, "UserGroup")
    exc = raised_sync(lambda: authority_objects(AuthGeneration, PermissionChecker))
    refused("a model with no authority gets no handle", exc, "AuthGeneration")


async def orm_checks(db: Database) -> None:
    print("\n── the set-based ORM verbs refuse a declaring model ──")
    checker = PermissionChecker(db)
    alice = await checker.create_user("wa-alice", "wa-password-0123456789")
    bob = await checker.create_user("wa-bob", "wa-password-0123456789")
    editors = await checker.create_group("wa-editors")
    await checker.grant_role(alice.id, editors.id)
    before = await db.query("SELECT * FROM hyper_user_groups ORDER BY id")

    grants = UserGroup.objects.using(db).filter(user_id=alice.id)
    refused(
        "UserGroup.objects.update() is refused by name",
        await raised(grants.update(user_id=bob.id)),
        "UserGroup",
        "update",
        "PermissionChecker",
    )
    refused(
        "UserGroup.objects.delete() is refused by name",
        await raised(grants.delete()),
        "UserGroup",
        "delete",
        "PermissionChecker",
    )
    refused(
        "UserGroup.objects.bulk_create() is refused by name",
        await raised(
            UserGroup.objects.using(db).bulk_create(
                [UserGroup(user_id=bob.id, group_id=editors.id)]
            )
        ),
        "UserGroup",
        "bulk_create",
    )
    row = await grants.first()
    row.group_id = editors.id
    refused(
        "UserGroup.objects.bulk_update() is refused by name",
        await raised(UserGroup.objects.using(db).bulk_update([row], ["group_id"])),
        "UserGroup",
        "bulk_update",
    )
    refused(
        "a transition() is an update and is refused too",
        await raised(
            grants.transition(expect={"group_id": editors.id}, set={"user_id": bob.id})
        ),
        "UserGroup",
    )
    after = await db.query("SELECT * FROM hyper_user_groups ORDER BY id")
    check(
        "every refused write left the grants exactly as they were",
        [dict(r) for r in before] == [dict(r) for r in after],
    )

    print("\n── the authority's own handle and verbs write ──")
    handle = authority_objects(UserGroup, PermissionChecker).using(db)
    count = await handle.filter(user_id=alice.id).count()
    check("the authority handle reads like any queryset", count == 1, str(count))
    await checker.revoke_role(alice.id, editors.id)
    check(
        "revoke_role (its delete runs through the handle) removed the grant",
        await UserGroup.objects.using(db).filter(user_id=alice.id).count() == 0,
    )
    removed = await handle.filter(user_id=alice.id).delete()
    check("the handle's delete is not refused", removed == 0, str(removed))

    print("\n── the column-scoped form refuses only the owned columns ──")
    users = User.objects.using(db).filter(id=bob.id)
    refused(
        "update(is_superuser=True) is refused, naming the column",
        await raised(users.update(is_superuser=True)),
        "User",
        "is_superuser",
        "PermissionChecker",
    )
    refused(
        "update(is_active=False) is refused",
        await raised(users.update(is_active=False)),
        "is_active",
    )
    written = await users.update(first_name="Robert")
    stored = await users.first()
    check(
        "an ordinary column is written",
        written == 1 and stored.first_name == "Robert" and not stored.is_superuser,
        f"{written} {stored.first_name} {stored.is_superuser}",
    )
    refused(
        "bulk_create of a user who is staff is refused",
        await raised(
            User.objects.using(db).bulk_create(
                [User(username="wa-sneaky", is_staff=True)]
            )
        ),
        "is_staff",
    )
    created = await User.objects.using(db).bulk_create([User(username="wa-plain")])
    check("bulk_create of a user at the defaults is allowed", len(created) == 1)
    refused(
        "bulk_update naming an owned column is refused",
        await raised(User.objects.using(db).bulk_update([stored], ["is_staff"])),
        "is_staff",
    )
    deleted = await User.objects.using(db).filter(username="wa-plain").delete()
    check("deleting a user is not the authority's to refuse", deleted == 1)
    check(
        "set_active (the authority's verb) moves is_active",
        await checker.set_active(bob.id, False) and not (await users.first()).is_active,
    )

    print("\n── an audit trail and the timeline refuse bulk writes ──")
    refused(
        "ActivityEvent.objects.delete() is refused",
        await raised(ActivityEvent.objects.using(db).filter(id__gt=0).delete()),
        "ActivityEvent",
    )
    refused(
        "StatusEvent.objects.update() is refused",
        await raised(StatusEvent.objects.using(db).filter(id__gt=0).update(status="x")),
        "StatusEvent",
        "TimelineManager",
    )


async def loaddata_checks(db: Database) -> None:
    print("\n── loaddata refuses a declaring table unless told to restore ──")
    group = await Group.objects.using(db).filter(name="wa-editors").first()
    user = await User.objects.using(db).filter(username="wa-alice").first()
    fixture = [
        {
            "model": "hyper_user_groups",
            "pk": 9001,
            "fields": {"user_id": user.id, "group_id": group.id, "tenant_id": None},
        }
    ]
    result = await loaddata(fixture, db=db)
    check(
        "the load is refused, naming the model and its authority",
        result.created == 0
        and any("UserGroup" in e and "PermissionChecker" in e for e in result.errors),
        str(result.errors),
    )
    check(
        "and nothing was written",
        await db.query_val("SELECT COUNT(*) FROM hyper_user_groups WHERE id = 9001")
        == 0,
    )
    restored = await loaddata(fixture, db=db, bypass_write_authority=True)
    check(
        "with bypass_write_authority the row is restored",
        restored.created == 1
        and await db.query_val("SELECT COUNT(*) FROM hyper_user_groups WHERE id = 9001")
        == 1,
        str(restored.errors),
    )
    users_fixture = [
        {
            "model": "hyper_users",
            "pk": 9101,
            "fields": {"username": "wa-loaded", "is_superuser": True},
        }
    ]
    result = await loaddata(users_fixture, db=db)
    check(
        "a user fixture that sets is_superuser is refused",
        result.created == 0 and any("is_superuser" in e for e in result.errors),
        str(result.errors),
    )
    plain_fixture = [
        {"model": "hyper_users", "pk": 9102, "fields": {"username": "wa-loaded-2"}}
    ]
    result = await loaddata(plain_fixture, db=db)
    check(
        "a user fixture that sets no owned column loads",
        result.created == 1,
        str(result.errors),
    )


def rest_checks() -> None:
    print("\n── a ModelViewSet over a one-writer table is refused at class creation ──")

    class GrantSerializer(ModelSerializer):
        class Meta:
            model = UserGroup
            fields = "__all__"

    def unrouted() -> None:
        class GrantViewSet(ModelViewSet):
            model = UserGroup
            serializer_class = GrantSerializer

    exc = raised_sync(unrouted)
    refused(
        "the unrouted viewset is refused, naming the hooks",
        exc,
        "UserGroup",
        "perform_create",
        "perform_destroy",
        "perform_update",
    )

    class RoutedGrantViewSet(ModelViewSet):
        model = UserGroup
        serializer_class = GrantSerializer

        async def perform_create(self, serializer):
            data = serializer.validated_data
            return await PermissionChecker(self.get_queryset()._get_db()).grant_role(
                data["user_id"], data["group_id"]
            )

        async def perform_update(self, serializer, instance):
            return instance

        async def perform_destroy(self, instance):
            return None

    check(
        "a viewset routing every write hook is accepted",
        RoutedGrantViewSet.model is UserGroup,
    )

    class GrantReader(ReadOnlyModelViewSet):
        model = UserGroup
        serializer_class = GrantSerializer

    check("a read-only viewset is accepted", GrantReader.model is UserGroup)

    class UserSerializer(ModelSerializer):
        class Meta:
            model = User
            fields = ["id", "username", "first_name", "is_staff"]

    class UserViewSet(ModelViewSet):
        model = User
        serializer_class = UserSerializer

    check(
        "a User viewset is not refused for the rest of the row",
        UserViewSet.model is User,
    )
    check(
        "a User viewset whose serializer keeps the owned flags read-only is accepted",
        UserSerializer._serializer_fields["is_staff"].read_only,
    )

    def writable_flag() -> None:
        class LeakySerializer(ModelSerializer):
            is_staff: bool = SerializerField()

            class Meta:
                model = User
                fields = ["id", "username", "is_staff"]

        class LeakyViewSet(ModelViewSet):
            model = User
            serializer_class = LeakySerializer

    exc = raised_sync(writable_flag)
    refused("a serializer making is_staff writable is refused", exc, "is_staff")


def assignable_checks() -> None:
    print("\n── one rule for which columns a generic form may assign ──")
    owned = {"is_staff", "is_superuser", "is_active", "password_hash", "last_login"}

    class UserUpdate(UpdateView):
        model = User

    class UserCreate(CreateView):
        model = User

    for view in (UserUpdate(), UserCreate()):
        fields = set(view.get_fields())
        check(
            f"{type(view).__name__}'s default fields leave out every editable=False column",
            not fields & owned and {"username", "email"} <= fields,
            str(sorted(fields)),
        )

    class UserForm(ModelForm):
        class Meta:
            model = User
            fields = "__all__"

    form_fields = set(UserForm._declared_fields)
    check(
        'a ModelForm with fields="__all__" binds no editable=False column',
        not form_fields & owned and "username" in form_fields,
        str(sorted(form_fields)),
    )

    class NamedForm(ModelForm):
        class Meta:
            model = User
            fields = ["username", "is_active"]

    check(
        "a column named explicitly is still bound (the author's decision)",
        "is_active" in NamedForm._declared_fields,
    )


def admin_checks() -> None:
    print("\n── HyperAdmin derives read-only from the declaration ──")
    admin = HyperAdmin(HyperApp(title="wa-admin"), prefix="/wa")
    config = admin.register(ObjectPermission, slug="wa-object-permissions")
    check(
        "a whole-table declarer registered without a writer is read-only",
        config.read_only,
    )

    plain_users = admin.register(User, slug="wa-users")
    check(
        "an editable=False column the registration does not route is read-only",
        {"is_staff", "is_superuser", "is_active", "last_login"}
        <= set(plain_users.readonly_fields),
        str(plain_users.readonly_fields),
    )

    def editable_list() -> None:
        admin.register(
            ActivityEvent,
            slug="wa-audit",
            list_editable=["verb"],
            list_display=["verb"],
        )

    exc = raised_sync(editable_list)
    check(
        "list_editable on a derived read-only declarer is refused at register()",
        isinstance(exc, ValueError) and "list_editable" in str(exc),
        repr(exc),
    )

    def raw_inline() -> None:
        admin.register(
            Group, slug="wa-groups", inlines=[InlineConfig(model_class=UserGroup)]
        )

    exc = raised_sync(raw_inline)
    check(
        "an inline over a declaring model with no writer is refused at register()",
        isinstance(exc, ValueError)
        and "UserGroup" in str(exc)
        and "writer" in str(exc),
        repr(exc),
    )


async def timeline_checks(db: Database) -> None:
    print("\n── the timeline manager checks the declared registry ──")
    register_timeline_entity("wa_widget", {"moderation": ["banned", "muted"]})
    tl = TimelineManager()
    exc = await raised(tl.add_event("wa_widget", 1, "moderation", "exploded", db=db))
    check(
        "an undeclared status is refused by the manager",
        isinstance(exc, ValueError) and "exploded" in str(exc),
        repr(exc),
    )
    exc = await raised(tl.add_event("wa_widget", 1, "vibes", "banned", db=db))
    check(
        "an undeclared category is refused by the manager",
        isinstance(exc, ValueError) and "vibes" in str(exc),
        repr(exc),
    )
    event = await tl.add_event("wa_widget", 1, "moderation", "banned", db=db)
    check("a declared status is written", event.id is not None)
    exc = raised_sync(
        lambda: register_timeline_entity("wa_widget", {"moderation": ["banned"]})
    )
    check(
        "a second, different declaration of the entity type is refused",
        isinstance(exc, TypeError) and "wa_widget" in str(exc),
        repr(exc),
    )


async def run_tests() -> None:
    declaration_checks()
    rest_checks()
    assignable_checks()
    admin_checks()
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await db.execute("DROP TABLE IF EXISTS hyper_status_events CASCADE")
        await create_table_for_model(StatusEvent, db=db)
        await orm_checks(db)
        await loaddata_checks(db)
        await timeline_checks(db)
    finally:
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
