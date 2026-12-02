"""Database-owned tokens cover SQL writers, rollback and row reincarnation."""
# hyper-test: db_isolated

import asyncio
from uuid import UUID

from hyperdjango.database import Database, set_db
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, change_token_ddl, generate_ddl_for_model
from hyperdjango.testkit import isolated_database_url


class TokenRow(TimestampMixin, Model):
    class Meta:
        table = "test_change_token_row"
        change_token = "version"

    id: str = Field(primary_key=True)
    version: str = Field(default="", editable=False)
    value: str = Field(default="initial")


async def main():
    for bad in ("bad;sql", "A", "a" * 64, "x.y", "x'", "x\n"):
        try:
            change_token_ddl(bad, "version")
        except ValueError:
            pass
        else:
            raise AssertionError(bad)
    original = TokenRow._meta.change_token
    TokenRow._meta.change_token = "missing"
    try:
        generate_ddl_for_model(TokenRow)
    except ValueError:
        pass
    else:
        raise AssertionError("missing field accepted")
    finally:
        TokenRow._meta.change_token = original
    db = Database(isolated_database_url())
    await db.connect()
    set_db(db)
    try:
        for sql in generate_ddl_for_model(TokenRow):
            await db.execute(sql)
        await TokenRow.objects.create(id="one", version="spoof")
        first = await TokenRow.objects.filter(id="one").first()
        UUID(first.version)
        await db.execute(
            "UPDATE test_change_token_row SET value=$1, version=$2 WHERE id=$3",
            "sql",
            first.version,
            "one",
        )
        second = await TokenRow.objects.filter(id="one").first()
        assert second.version != first.version and second.value == "sql"
        try:
            async with db.transaction():
                await TokenRow.objects.filter(id="one").update(value="rollback")
                pending = await TokenRow.objects.filter(id="one").first()
                assert pending.version != second.version
                raise ValueError("rollback")
        except ValueError:
            pass
        restored = await TokenRow.objects.filter(id="one").first()
        assert restored.version == second.version and restored.value == "sql"
        await TokenRow.objects.filter(id="one").delete()
        await TokenRow.objects.create(id="one")
        recreated = await TokenRow.objects.filter(id="one").first()
        assert recreated.version not in (first.version, second.version)
        for sql in change_token_ddl("test_change_token_row", "version"):
            await db.execute(sql)
        await TokenRow.objects.filter(id="one").update(value="rerun")
        final = await TokenRow.objects.filter(id="one").first()
        assert final.version != recreated.version
        print("change_token: 13 passed, 0 failed")
    finally:
        await db.execute("DROP TABLE IF EXISTS test_change_token_row")
        await db.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
