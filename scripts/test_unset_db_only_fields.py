"""An omitted database-only column holds None on every construction path.

# hyper-test: db_isolated

Run: uv run hyper-test unset_db_only_fields

What was wrong
--------------
A column declared with database metadata only — ``id: int =
Field(primary_key=True, auto=True)``, ``username: str = Field(unique=True)``,
``owner_id: int = Field(foreign_key=...)`` — declares no default, and the
constructor is lenient about it so an unsaved ``User(username=...)`` or a
partial ``Post(id=5)`` builds. ``_compile_model_fields`` made that leniency by
leaving the declaration itself as the field's default, so every constructor
that filled an omitted field (the native ultra-fast init, the hybrid init, the
standard path, ``model_validate``, ``model_construct``, ``json_loads_model``,
``from_validated_data``) put the ONE ``FieldInfo`` the class statement built on
the instance: ``User(username="a").id`` was a ``FieldInfo`` until ``save()``
replaced it. Every reader of a column then had to unwrap it — ``_resolve_value``
per saved column, ``_declared_value`` per validated write, the dirty-tracking
comparison, the token/public-id "needs generating" tests, the ownership and
versioning mixins and the tenant guard — and any reader that did not (a
serializer, a template, ``obj.id is None``, JSON) saw a truthy foreign object.

What this proves
----------------
Every construction path gives an omitted database-only column None — never a
``FieldInfo``, anywhere in the instance dictionary — and keeps a supplied value.
The class table still says the field declares no default and is not required
(so a ``Field(unique=True)`` NOT NULL column still counts as not-null for keyset
ordering, and the JSON schema states no default for it). An unsaved instance's
``pk`` is None and it is not persisted; ``save()`` INSERTs it and the key the
database generated replaces the None; saving again UPDATEs the same row. The
guards that used to test for a ``FieldInfo`` answer by None: ``save_as`` stamps
``created_by`` once, a strict tenant model with no ``tenant_id`` is refused,
and a model with one is not.

Measured peak RSS: the file finishes in about a second, before the runner's
sampler takes a sample. One interpreter, one connection, a few rows.
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hyperdjango import _hyperdjango_native as native  # noqa: E402
from hyperdjango.auth.user import User  # noqa: E402
from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.mixins import OwnershipMixin, TimestampMixin  # noqa: E402
from hyperdjango.models import Field, Model, create_table_for_model  # noqa: E402
from hyperdjango.tenancy import (  # noqa: E402
    TenantMixin,
    TenantWriteRefused,
)
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)
from hyperdjango.validation.core import BaseModel, field_validator  # noqa: E402
from hyperdjango.validation.core.fields import _MISSING, FieldInfo  # noqa: E402
from hyperdjango.validation.core.model import field_has_default  # noqa: E402

DB_URL = isolated_database_url()


class UnsetPlain(TimestampMixin, Model):
    """Ultra-fast native init."""

    class Meta:
        table = "unset_plain"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(unique=True)
    owner_id: int | None = Field(foreign_key="unset_plain.id")
    note: str = ""


class UnsetValidated(TimestampMixin, Model):
    """A field validator: the standard (Python) init path."""

    class Meta:
        table = "unset_validated"

    id: int = Field(primary_key=True, auto=True)
    name: str = ""

    @field_validator("name")
    @classmethod
    def _strip(cls, value: str) -> str:
        return value.strip()


class UnsetHybrid(TimestampMixin, Model):
    """A pattern keeps one field off the native plan: the hybrid init path."""

    class Meta:
        table = "unset_hybrid"

    id: int = Field(primary_key=True, auto=True)
    code: str = Field(default="", pattern=r"^[a-z]*\Z")


class UnsetOwned(TimestampMixin, OwnershipMixin, Model):
    class Meta:
        table = "unset_owned"

    id: int = Field(primary_key=True, auto=True)
    title: str = ""


class UnsetTenantRow(TimestampMixin, TenantMixin, Model):
    class Meta:
        table = "unset_tenant_rows"

    id: int = Field(primary_key=True, auto=True)
    title: str = ""


class UnsetSchema(BaseModel):
    """A plain validation schema carrying a database-only declaration."""

    id: int = Field(primary_key=True)
    label: str = "x"


def _holds_no_declaration(instance: object) -> bool:
    return not any(isinstance(v, FieldInfo) for v in vars(instance).values())


def check_paths_are_the_ones_named() -> None:
    check(
        "UnsetPlain takes the ultra-fast native init",
        UnsetPlain.__dhi_use_ultra_fast__,
    )
    check(
        "UnsetValidated takes the standard init",
        UnsetValidated.__dhi_has_custom_validators__
        and not UnsetValidated.__dhi_use_ultra_fast__,
    )
    check(
        "UnsetHybrid takes the hybrid init",
        not UnsetHybrid.__dhi_use_ultra_fast__
        and not UnsetHybrid.__dhi_has_custom_validators__
        and UnsetHybrid.__dhi_compiled_specs__ is not None
        and bool(UnsetHybrid.__dhi_nested_field_specs__),
    )


def check_every_path_gives_none() -> None:
    json_target = object.__new__(UnsetPlain)
    json_result = native.json_loads_model(
        '{"note": "n"}', json_target, UnsetPlain.__dhi_compiled_specs__, 0
    )
    check("json_loads_model accepted the payload", json_result is None)
    built = {
        "User(...)": (User(username="alice"), ("id",)),
        "ultra-fast init": (UnsetPlain(), ("id", "name", "owner_id")),
        "standard init": (UnsetValidated(name=" x "), ("id",)),
        "hybrid init": (UnsetHybrid(code="ab"), ("id",)),
        "model_validate (native)": (UnsetPlain.model_validate({}), ("id", "name")),
        "model_validate (standard)": (UnsetValidated.model_validate({}), ("id",)),
        "model_validate_json": (UnsetPlain.model_validate_json("{}"), ("id",)),
        "model_construct": (UnsetPlain.model_construct(), ("id", "name", "owner_id")),
        "from_validated_data": (UnsetPlain.from_validated_data({}), ("id", "name")),
        "json_loads_model": (json_target, ("id", "name", "owner_id")),
        "schema": (UnsetSchema(), ("id",)),
    }
    for label, (instance, names) in built.items():
        values = {name: vars(instance).get(name, "<absent>") for name in names}
        check(
            f"{label}: omitted database-only columns hold None",
            all(v is None for v in values.values()),
            f"values={values!r}",
        )
        check(
            f"{label}: no FieldInfo anywhere on the instance",
            _holds_no_declaration(instance),
            f"dict={vars(instance)!r}",
        )
    check(
        "standard init still ran its validator", built["standard init"][0].name == "x"
    )
    check(
        "supplied values are kept",
        UnsetPlain(id=5, name="n", owner_id=3).id == 5
        and UnsetValidated(id=6).id == 6
        and UnsetHybrid(id=7).id == 7
        and UnsetPlain.model_construct(id=8).id == 8,
    )
    check(
        "an unsaved instance has no key and is not persisted",
        UnsetPlain().pk is None and not UnsetPlain().is_persisted,
    )


def check_class_table_unchanged() -> None:
    spec = UnsetPlain.__dhi_fields__["name"]
    check(
        "a database-only field declares no default and is not required",
        spec["default"] is _MISSING
        and not spec["required"]
        and not field_has_default(UnsetPlain, "name"),
        f"spec default={spec['default']!r} required={spec['required']!r}",
    )
    check(
        "a unique NOT NULL database-only column still orders totally",
        UnsetPlain.objects.filter().is_totally_ordered(("name",)),
    )
    schema = UnsetPlain.model_json_schema()
    props = schema["properties"]
    check(
        "the JSON schema states no default for a database-only field",
        "default" not in props["id"]
        and "default" not in props["name"]
        and props["note"].get("default") == "",
        f"props={props!r}",
    )
    check(
        "an omitted database-only field is not required by the schema",
        "id" not in schema.get("required", []),
    )


async def check_guards_answer_by_none() -> None:
    with override_setting("TENANT_STRICT", True):
        # The operator path (unscoped(), no tenant context) must name its
        # tenant: an omitted tenant_id reads as None and is refused.
        refused = False
        try:
            UnsetTenantRow()._scope_insert(operator=True)
        except TenantWriteRefused:
            refused = True
        check("an operator row with no tenant_id is refused", refused)
        UnsetTenantRow(tenant_id=7)._scope_insert(operator=True)
        check("an operator row naming its tenant_id is not refused", True)


async def check_save_round_trip(db: Database) -> None:
    row = UnsetPlain(name="first")
    await row.save(db=db)
    first_id = row.id
    check(
        "save() INSERTs and the generated key replaces the None",
        type(first_id) is int and row.pk == first_id and row.is_persisted,
        f"id={first_id!r}",
    )
    row.note = "changed"
    await row.save(db=db)
    stored = await db.query("SELECT id, note FROM unset_plain ORDER BY id")
    check(
        "a second save() UPDATEs the same row",
        stored == [{"id": first_id, "note": "changed"}],
        f"rows={stored!r}",
    )
    loaded = await UnsetPlain.objects.get(id=first_id)
    check(
        "the loaded row reads back what was written",
        loaded.id == first_id and loaded.name == "first" and loaded.owner_id is None,
    )

    owned = UnsetOwned(title="t")
    await owned.save_as(11, db=db)
    await owned.save_as(12, db=db)
    check(
        "save_as stamps created_by once and updated_by every time",
        owned.created_by == 11 and owned.updated_by == 12,
        f"created_by={owned.created_by!r} updated_by={owned.updated_by!r}",
    )


async def run() -> bool:
    check_paths_are_the_ones_named()
    check_every_path_gives_none()
    check_class_table_unchanged()
    await check_guards_answer_by_none()
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    try:
        for model in (UnsetPlain, UnsetOwned):
            await create_table_for_model(model, db=db, drop=True)
        await check_save_round_trip(db)
    finally:
        for table in ("unset_plain", "unset_owned"):
            await db.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
        await db.disconnect()
    return finish()


def main() -> bool:
    return asyncio.run(run())


if __name__ == "__main__":
    run_main(main)
