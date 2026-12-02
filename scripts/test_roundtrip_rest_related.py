"""Round-trip audit, REST relation fields: a related row is served and read back as the same row.

# hyper-test: db_isolated

Run: uv run hyper-test roundtrip_rest_related

What was wrong
--------------
``PrimaryKeyRelatedField`` ran every input through ``int()``: ``1.9`` was read
as the row with pk 1 and ``True`` as pk 1 — a different row than the client
named, or a value that names no row at all, accepted silently.
``SlugRelatedField`` answered ``""`` for an object that has no slug attribute
instead of failing.

What this proves
----------------
For each row, ``to_representation`` → the platform JSON writer and parser →
``to_internal_value`` gives back that row's key (the pk, or the pk a slug
resolves to), single and ``many``. A pk that is not an int or the canonical
decimal text of one — a float, a bool, "01", " 1", "1.0" — is refused by name,
and so is a pk no row has.

Peak RSS: under 80 MB — three rows.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable

from hyperdjango.database import Database, set_db
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.native import fast_json_dumps, fast_json_loads
from hyperdjango.rest import PrimaryKeyRelatedField, SlugRelatedField, ValidationError
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()


class Author(TimestampMixin, Model):
    class Meta:
        table = "rt_related_authors"

    id: int = Field(primary_key=True, auto=True)
    handle: str = Field(unique=True)


def _wire(value: object) -> object:
    return fast_json_loads(fast_json_dumps(value))


async def _refused(label: str, call: Awaitable[object]) -> None:
    try:
        got = await call
    except ValidationError:
        check(f"{label} — refused", True)
        return
    check(label, False, f"accepted as {got!r}")


async def run() -> None:
    await create_table_for_model(Author, db=None, drop=True)
    rows = [Author(handle=h) for h in ("alice", "bob", "carol")]
    for row in rows:
        await row.save()

    pk_field = PrimaryKeyRelatedField(queryset=Author.objects)
    many_pk = PrimaryKeyRelatedField(queryset=Author.objects, many=True)
    slug_field = SlugRelatedField(queryset=Author.objects, slug_field="handle")

    for row in rows:
        back = await pk_field.to_internal_value(
            _wire(await pk_field.to_representation(row))
        )
        check(
            f"pk field: {row.handle} reads back as its pk",
            back == row.id and type(back) is int,
            repr(back),
        )
        text_back = await pk_field.to_internal_value(str(row.id))
        check(
            f"pk field: the text {row.id!s} is that pk",
            text_back == row.id,
            repr(text_back),
        )
        slug_back = await slug_field.to_internal_value(
            _wire(await slug_field.to_representation(row))
        )
        check(
            f"slug field: {row.handle} reads back as its pk",
            slug_back == row.id,
            repr(slug_back),
        )
    all_back = await many_pk.to_internal_value(
        _wire(await many_pk.to_representation(rows))
    )
    check(
        "pk field (many) reads every row back",
        all_back == [r.id for r in rows],
        repr(all_back),
    )

    first = rows[0].id
    for label, value in (
        ("a float that truncates to a real pk", first + 0.9),
        ("a bool", True),
        ("the float form of a real pk", float(first)),
        ("text with a leading zero", f"0{first}"),
        ("text with a space", f" {first}"),
        ("text with a fraction", f"{first}.0"),
        ("a pk no row has", 10**9),
    ):
        await _refused(
            f"pk field refuses {label} ({value!r})", pk_field.to_internal_value(value)
        )

    class NoHandle:
        pass

    try:
        got = slug_field.represent_read(NoHandle())
    except AttributeError:
        check("slug field refuses an object without its slug attribute", True)
    else:
        check(
            "slug field refuses an object without its slug attribute", False, repr(got)
        )


def main() -> bool:
    loop = asyncio.new_event_loop()
    db = Database(DB_URL, max_size=2)
    loop.run_until_complete(db.connect())
    set_db(db)
    try:
        loop.run_until_complete(run())
    finally:
        loop.run_until_complete(db.disconnect())
        loop.close()
    return finish()


if __name__ == "__main__":
    run_main(main)
