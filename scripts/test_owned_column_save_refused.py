# hyper-test: db_isolated
"""A column-scoped write authority's columns are refused by ``save()`` on every model.

What was wrong. ``Meta.write_authority`` with ``columns`` names the columns one
service owns. The set-based ORM verbs refused them, but instance ``save()`` of a
stored row was open everywhere except ``User``, which carried its own override
(a hand-written owned-column table, a ``save()`` wrapper and a
``record_authority_write``). Any other model declaring owned columns — a
metering flag, a service's karma counter — could have the column changed by
``row.col = x; await row.save()``, skipping whatever the owner does beside the
write, and nothing refused it.

Why it mattered. The owner of a column exists because writing the value alone
is wrong: it audits, ends sessions, moves a generation, or keeps a counter
atomic. A ``save()`` that wrote the column did none of it, silently.

What this proves. ``Model._update`` refuses, from the very column set it would
write, a ``save()`` of a stored row that changed an owned column or names one
in ``update_fields``, with a ``WriteAuthorityError`` naming the column's
declared verb, and writes nothing; a save that leaves the owned column as read
writes the rest of the row; an INSERT carrying the column is open; the owner's
own write through ``authority_objects`` followed by
``record_authority_write`` on the instance it holds lets a later save of that
same instance write its ordinary columns; ``record_authority_write`` refuses a
column the authority does not own; and ``User`` — which lost its override —
still refuses a changed ``is_active`` naming ``PermissionChecker.set_active``.
"""

import asyncio

from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.expressions import F
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.write_authority import (
    WriteAuthority,
    WriteAuthorityError,
    authority_objects,
)

DB_URL = isolated_database_url()
TABLE = "ocs_scored"
PASSWORD = "owned-column-save-password-7f3a"


class Scored(TimestampMixin, Model):
    """A row one column of which its own verb owns."""

    class Meta:
        table = TABLE
        write_authority = WriteAuthority(
            # The module is __main__ under the runner: the path is built from
            # it so the verb's own handle is admitted.
            services=(f"{__name__}.Scored",),
            columns=frozenset({"score"}),
            verbs=(("score", "Scored.bump"),),
        )

    id: int = Field(primary_key=True, auto=True)
    label: str = Field(default="")
    score: int = Field(default=0, editable=False)

    async def bump(self, delta: int, db: Database) -> None:
        """The one score writer: atomic, then mirrored onto this instance."""
        rows = await (
            authority_objects(Scored, Scored)
            .using(db)
            .filter(id=self.id)
            .update(score=F("score") + delta, returning=["score"])
        )
        self.record_authority_write(score=rows[0]["score"])


async def refused(awaitable) -> str:
    """The WriteAuthorityError message the write raised, or '' when it wrote."""
    try:
        await awaitable
    except WriteAuthorityError as exc:
        return str(exc)
    return ""


async def stored(db: Database, row_id: int) -> Scored:
    return await Scored.objects.using(db).filter(id=row_id).first()


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await db.execute(f"DROP TABLE IF EXISTS {TABLE} CASCADE")
        await create_table_for_model(Scored, db=db)

        created = Scored(label="a", score=5)
        message = await refused(created.save(db=db))
        check(
            "an INSERT carrying an owned column is open",
            message == "" and (await stored(db, created.id)).score == 5,
            message,
        )

        row = await stored(db, created.id)
        row.score = 99
        message = await refused(row.save(db=db))
        check(
            "save() of a changed owned column is refused, naming its verb",
            "score" in message and "Scored.bump" in message,
            message,
        )
        check(
            "the refused save wrote nothing",
            (await stored(db, created.id)).score == 5,
        )

        row = await stored(db, created.id)
        message = await refused(row.save(db=db, update_fields=["score"]))
        check(
            "update_fields naming an owned column is refused",
            "Scored.bump" in message,
            message,
        )

        row = await stored(db, created.id)
        row.label = "renamed"
        message = await refused(row.save(db=db))
        check(
            "a save that leaves the owned column as read writes the rest",
            message == "" and (await stored(db, created.id)).label == "renamed",
            message,
        )

        row = await stored(db, created.id)
        await row.bump(3, db)
        row.label = "after-bump"
        message = await refused(row.save(db=db))
        after = await stored(db, created.id)
        check(
            "the verb's own write, then a save of the same instance, both land",
            message == "" and after.score == 8 and after.label == "after-bump",
            f"{message!r} score={after.score} label={after.label!r}",
        )

        try:
            row.record_authority_write(label="x")
            stray = ""
        except ValueError as exc:
            stray = str(exc)
        check(
            "record_authority_write refuses a column the authority does not own",
            "label" in stray,
            stray,
        )

        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        checker = PermissionChecker(db)
        account = await checker.create_user("ocs-account", PASSWORD)
        loaded = await User.objects.using(db).filter(id=account.id).first()
        loaded.is_active = False
        message = await refused(loaded.save(db=db))
        check(
            "User keeps refusing a changed is_active, naming set_active",
            "is_active" in message and "PermissionChecker.set_active" in message,
            message,
        )
        check(
            "the refused User save left the account active",
            (await User.objects.using(db).filter(id=account.id).first()).is_active,
        )
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {TABLE} CASCADE")
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> int:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
