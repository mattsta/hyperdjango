"""
Test DDL generation platform fixes: on_delete, unique_together, NOT NULL inference.

# hyper-test: unit
"""

import sys
import uuid
from datetime import datetime
from enum import StrEnum

from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    DatabaseDefault,
    Field,
    Model,
    generate_ddl_for_model,
    insert_returning_columns,
)

PASS = 0
FAIL = 0
ERRORS: list[str] = []


def check(name: str, condition: bool, detail: str = ""):
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        msg = f"  FAIL  {name}"
        if detail:
            msg += f": {detail}"
        print(msg)
        ERRORS.append(msg)


def get_ddl(model_cls) -> str:
    """The CREATE TABLE statement `hyper setup` emits for this model.

    generate_ddl_for_model is the single source of truth for schema — the CLI's
    setup path, create_table_for_model and the RBAC bootstrap all call it. The
    test asks it the same question rather than re-deriving column clauses of its
    own, which could only ever drift away from what actually reaches the
    database. Element 0 is the CREATE TABLE; the rest are triggers and indexes.
    """
    return generate_ddl_for_model(model_cls)[0]


def main():
    print("=" * 60)
    print("DDL Platform Fixes Tests")
    print("=" * 60)

    # ── 1. on_delete support ──
    print("\n--- on_delete support ---")

    class Parent(TimestampMixin, Model):
        class Meta:
            table = "test_parent"

        id: int = Field(primary_key=True, auto=True)
        name: str = Field()

    class ChildCascade(TimestampMixin, Model):
        class Meta:
            table = "test_child_cascade"

        id: int = Field(primary_key=True, auto=True)
        parent_id: int = Field(foreign_key=Parent, on_delete="CASCADE")

    class ChildSetNull(TimestampMixin, Model):
        class Meta:
            table = "test_child_setnull"

        id: int = Field(primary_key=True, auto=True)
        parent_id: int | None = Field(
            default=None, foreign_key=Parent, on_delete="SET NULL"
        )

    ddl_cascade = get_ddl(ChildCascade)
    check("CASCADE in DDL", "ON DELETE CASCADE" in ddl_cascade, ddl_cascade)

    ddl_setnull = get_ddl(ChildSetNull)
    check("SET NULL in DDL", "ON DELETE SET NULL" in ddl_setnull, ddl_setnull)

    class ChildNoAction(TimestampMixin, Model):
        class Meta:
            table = "test_child_noaction"

        id: int = Field(primary_key=True, auto=True)
        parent_id: int = Field(foreign_key=Parent)

    ddl_noaction = get_ddl(ChildNoAction)
    check(
        "No on_delete = no ON DELETE clause",
        "ON DELETE" not in ddl_noaction,
        ddl_noaction,
    )

    # ── 2. unique_together support ──
    print("\n--- unique_together support ---")

    class JunctionTable(Model):
        class Meta:
            table = "test_junction"
            unique_together = [("user_id", "group_id")]

        id: int = Field(primary_key=True, auto=True)
        user_id: int = Field()
        group_id: int = Field()

    ddl_junction = get_ddl(JunctionTable)
    check(
        'UNIQUE ("user_id", "group_id") in DDL',
        'UNIQUE ("user_id", "group_id")' in ddl_junction,
        ddl_junction,
    )

    class MultiUnique(Model):
        class Meta:
            table = "test_multi_unique"
            unique_together = [("codename", "model_name"), ("tenant_id", "name")]

        id: int = Field(primary_key=True, auto=True)
        codename: str = Field()
        model_name: str = Field()
        tenant_id: int = Field(default=0)
        name: str = Field()

    ddl_multi = get_ddl(MultiUnique)
    check(
        "First composite UNIQUE",
        'UNIQUE ("codename", "model_name")' in ddl_multi,
        ddl_multi,
    )
    check(
        "Second composite UNIQUE",
        'UNIQUE ("tenant_id", "name")' in ddl_multi,
        ddl_multi,
    )

    # ── 3. NOT NULL inference ──
    print("\n--- NOT NULL inference ---")

    class NullTest(TimestampMixin, Model):
        class Meta:
            table = "test_null"

        id: int = Field(primary_key=True, auto=True)
        required_str: str = Field()  # NOT NULL (str, no default)
        required_int: int = Field()  # NOT NULL (int, no default)
        optional_str: str | None = Field(default=None)  # nullable
        defaulted_str: str = Field(default="")  # NOT NULL with DEFAULT
        required_bool: bool = Field(default=False)  # NOT NULL with DEFAULT

    ddl_null = get_ddl(NullTest)
    check("required_str NOT NULL", '"required_str" TEXT NOT NULL' in ddl_null, ddl_null)
    check(
        "required_int NOT NULL", '"required_int" INTEGER NOT NULL' in ddl_null, ddl_null
    )
    check(
        "optional_str no NOT NULL",
        '"optional_str" TEXT NOT NULL' not in ddl_null,
        ddl_null,
    )
    check(
        "defaulted_str NOT NULL + DEFAULT",
        "\"defaulted_str\" TEXT NOT NULL DEFAULT ''" in ddl_null,
        ddl_null,
    )
    check(
        "required_bool NOT NULL + DEFAULT",
        '"required_bool" BOOLEAN NOT NULL DEFAULT FALSE' in ddl_null,
        ddl_null,
    )

    # PK and auto fields should NOT get extra NOT NULL (PK implies NOT NULL)
    check(
        "PK no extra NOT NULL",
        '"id" SERIAL PRIMARY KEY' in ddl_null
        and '"id" SERIAL NOT NULL' not in ddl_null,
        ddl_null,
    )

    # ── 4. RBAC models produce correct DDL ──
    print("\n--- RBAC model DDL correctness ---")

    from hyperdjango.auth.user import (
        Group,
        GroupPermission,
        Permission,
        User,
        UserGroup,
        UserPermission,
    )

    ddl_user = get_ddl(User)
    check(
        "User.username UNIQUE", '"username" TEXT NOT NULL UNIQUE' in ddl_user, ddl_user
    )

    ddl_perm = get_ddl(Permission)
    check(
        "Permission unique_together",
        'UNIQUE ("codename", "model_name")' in ddl_perm,
        ddl_perm,
    )

    ddl_group = get_ddl(Group)
    # Role names are unique per scope (global rows via a partial index in
    # the models' Meta.indexes, tenant-owned rows via the composite constraint).
    check(
        "Group.name per-scope UNIQUE",
        'UNIQUE ("name", "tenant_kind", "tenant_id")' in ddl_group,
        ddl_group,
    )
    check("Group.parent_id SET NULL", "ON DELETE SET NULL" in ddl_group, ddl_group)

    ddl_ug = get_ddl(UserGroup)
    check("UserGroup.user_id CASCADE", "ON DELETE CASCADE" in ddl_ug, ddl_ug)
    check(
        "UserGroup unique_together",
        'UNIQUE ("user_id", "group_id", "tenant_kind", "tenant_id")' in ddl_ug,
        ddl_ug,
    )

    ddl_up = get_ddl(UserPermission)
    check("UserPermission CASCADE", "ON DELETE CASCADE" in ddl_up, ddl_up)
    check(
        "UserPermission unique_together is tenant-scoped",
        'UNIQUE ("user_id", "permission_id", "tenant_kind", "tenant_id")' in ddl_up,
        ddl_up,
    )

    ddl_gp = get_ddl(GroupPermission)
    check("GroupPermission CASCADE", "ON DELETE CASCADE" in ddl_gp, ddl_gp)
    check(
        "GroupPermission unique_together is tenant-scoped",
        'UNIQUE ("group_id", "permission_id", "tenant_kind", "tenant_id")' in ddl_gp,
        ddl_gp,
    )
    # A scope is a kind AND an id or neither: organization 7 and plain tenant
    # 7 are different tenants, and a half-set pair names no tenant at all.
    for constraint, ddl in (
        ("chk_hyper_groups_tenant_pair", ddl_group),
        ("chk_hyper_user_groups_tenant_pair", ddl_ug),
        ("chk_hyper_user_permissions_tenant_pair", ddl_up),
        ("chk_hyper_group_permissions_tenant_pair", ddl_gp),
    ):
        check(f"{constraint} is declared", constraint in ddl, ddl)

    # ── 5. Model.to_dict() ──
    print("\n--- Model.to_dict() ---")

    from hyperdjango.auth.user import User

    user = User(
        id=1,
        username="testuser",
        email="test@example.com",
        password_hash="$argon2id$secret",
        first_name="Test",
        last_name="User",
        is_active=True,
        is_staff=False,
        is_superuser=False,
    )

    d = user.to_dict()
    check("to_dict includes id", d.get("id") == 1, f"got {d.get('id')}")
    check("to_dict includes username", d.get("username") == "testuser", str(d))
    check("to_dict includes email", d.get("email") == "test@example.com", str(d))
    check(
        "to_dict excludes password_hash (Field exclude=True)",
        "password_hash" not in d,
        f"keys: {list(d.keys())}",
    )
    check("to_dict includes is_staff", "is_staff" in d, f"keys: {list(d.keys())}")

    # Explicit exclude parameter
    d2 = user.to_dict(exclude={"email", "first_name"})
    check("exclude param removes email", "email" not in d2, str(d2))
    check("exclude param removes first_name", "first_name" not in d2, str(d2))
    check("exclude param keeps username", d2.get("username") == "testuser", str(d2))

    # Explicit include parameter (allowlist overrides all exclusions)
    d3 = user.to_dict(include={"id", "username", "password_hash"})
    check("include allowlist: has id", d3.get("id") == 1, str(d3))
    check("include allowlist: has username", d3.get("username") == "testuser", str(d3))
    check(
        "include allowlist: overrides exclude — has password_hash",
        d3.get("password_hash") == "$argon2id$secret",
        str(d3),
    )
    check(
        "include allowlist: only 3 keys",
        len(d3) == 3,
        f"got {len(d3)} keys: {list(d3.keys())}",
    )

    # Model without exclude fields
    class SimpleModel(TimestampMixin, Model):
        class Meta:
            table = "test_simple_todict"

        id: int = Field(primary_key=True, auto=True)
        name: str = Field()
        value: int = Field(default=0)

    obj = SimpleModel(id=1, name="hello", value=42)
    sd = obj.to_dict()
    check("simple to_dict has all fields", "name" in sd and "value" in sd, str(sd))
    check(
        "simple to_dict has timestamps", "created_at" in sd, f"keys: {list(sd.keys())}"
    )

    # ── 6. INSERT read-back columns for db_default ──
    # A column with a DB-side DEFAULT is left out of the INSERT so PostgreSQL
    # applies it; every such column must come back via RETURNING, or the
    # instance keeps None for a value the database already assigned.

    class ReadBack(TimestampMixin, Model):
        class Meta:
            table = "test_ddl_readback"

        id: int = Field(primary_key=True, auto=True)
        name: str = Field()
        quantity: int = Field(db_default=0)
        created: datetime = Field(db_default=DatabaseDefault("now()"))

    meta = ReadBack._meta

    cols_all_defaulted = ("created_at", "updated_at", "name")
    rb = insert_returning_columns(meta, cols_all_defaulted)
    check(
        "read-back: auto_field comes first",
        rb[0] == "id",
        f"got {rb}",
    )
    check(
        "read-back: every omitted db_default column is returned",
        set(rb) == {"id", "quantity", "created"},
        f"got {rb}",
    )
    check(
        "read-back: order follows the model's column order",
        rb == tuple(c for c in ("id", "quantity", "created") if c in rb),
        f"got {rb}",
    )

    rb_explicit = insert_returning_columns(
        meta, ("created_at", "updated_at", "name", "quantity", "created")
    )
    check(
        "read-back: a column supplied explicitly is not returned",
        rb_explicit == ("id",),
        f"got {rb_explicit}",
    )

    rb_partial = insert_returning_columns(
        meta, ("created_at", "updated_at", "name", "quantity")
    )
    check(
        "read-back: only the omitted db_default columns are returned",
        rb_partial == ("id", "created"),
        f"got {rb_partial}",
    )

    class ReadBackUuidPk(TimestampMixin, Model):
        class Meta:
            table = "test_ddl_readback_uuid"

        id: uuid.UUID = Field(
            primary_key=True, db_default=DatabaseDefault("gen_random_uuid()")
        )
        title: str = Field()

    rb_uuid = insert_returning_columns(
        ReadBackUuidPk._meta, ("created_at", "updated_at", "title")
    )
    check(
        "read-back: db_default PK alone keeps the single-column fast path",
        rb_uuid == ("id",),
        f"got {rb_uuid}",
    )
    check(
        "read-back: no duplicate when the PK is also the returned column",
        len(rb_uuid) == len(set(rb_uuid)),
        f"got {rb_uuid}",
    )

    class ReadBackNoDefaults(TimestampMixin, Model):
        class Meta:
            table = "test_ddl_readback_plain"

        id: int = Field(primary_key=True, auto=True)
        name: str = Field()

    rb_plain = insert_returning_columns(
        ReadBackNoDefaults._meta, ("created_at", "updated_at", "name")
    )
    check(
        "read-back: a plain SERIAL model returns only its auto column",
        rb_plain == ("id",),
        f"got {rb_plain}",
    )

    # ── 7. Bare Python defaults produce a DEFAULT clause ──
    #
    # A field may be declared without Field(): `count: int = 0` puts the value
    # itself on the class, not a FieldInfo. DDL generation must read the default
    # off that value instead of asking it for FieldInfo-only attributes — which
    # raised AttributeError and took `hyper setup` down for the whole model.
    print("\n=== 7. Bare Python defaults ===")

    class BareStatus(StrEnum):
        DRAFT = "draft"
        PUBLISHED = "published"

    class BareDefaultsModel(TimestampMixin, Model):
        class Meta:
            table = "test_ddl_bare_defaults"

        id: int = Field(primary_key=True, auto=True)
        title: str = Field(max_length=100)
        name: str = "unnamed"
        count: int = 0
        ratio: float = 1.5
        flag: bool = True
        status: BareStatus = BareStatus.DRAFT
        note: str | None = None

    ddl = generate_ddl_for_model(BareDefaultsModel)[0]
    check("bare defaults: DDL generates at all", "CREATE" in ddl, ddl)
    check(
        "bare defaults: str default quoted",
        "\"name\" TEXT NOT NULL DEFAULT 'unnamed'" in ddl,
        ddl,
    )
    check(
        "bare defaults: int default", '"count" INTEGER NOT NULL DEFAULT 0' in ddl, ddl
    )
    check(
        "bare defaults: float default",
        '"ratio" DOUBLE PRECISION NOT NULL DEFAULT 1.5' in ddl,
        ddl,
    )
    check(
        "bare defaults: bool default",
        '"flag" BOOLEAN NOT NULL DEFAULT TRUE' in ddl,
        ddl,
    )
    check(
        "bare defaults: enum default uses its VALUE, not its repr",
        "\"status\" TEXT NOT NULL DEFAULT 'draft'" in ddl,
        ddl,
    )
    check(
        "bare defaults: a bare None default stays nullable with no DEFAULT",
        '"note" TEXT' in ddl
        and '"note" TEXT NOT NULL' not in ddl
        and "DEFAULT 'None'" not in ddl,
        ddl,
    )
    check(
        "bare defaults: Field()-declared columns are unaffected",
        '"title" TEXT NOT NULL' in ddl and '"title" TEXT NOT NULL DEFAULT' not in ddl,
        ddl,
    )

    # A Field()-declared default and a bare one of the same value agree.
    class FieldDeclaredModel(TimestampMixin, Model):
        class Meta:
            table = "test_ddl_field_declared"

        id: int = Field(primary_key=True, auto=True)
        count: int = Field(default=0)

    field_ddl = generate_ddl_for_model(FieldDeclaredModel)[0]
    check(
        "bare and Field()-declared defaults emit the same clause",
        '"count" INTEGER NOT NULL DEFAULT 0' in field_ddl,
        field_ddl,
    )

    # ── Summary ──
    print(f"\n{'=' * 60}")
    print(f"Results: {PASS} passed, {FAIL} failed")
    if ERRORS:
        print("\nFailures:")
        for e in ERRORS:
            print(f"  {e}")
    print("=" * 60)
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
