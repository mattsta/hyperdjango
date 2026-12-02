"""A cached query result is versioned by every table its query reads.

The query-result cache (``.cache(ttl)``, ``Meta.cache_ttl_seconds``) keys a result by
the version of each table ``QuerySet._get_involved_tables`` names, and every
write bumps its table's version. A table the query reads but the list omits is
a table whose writes leave the cached answer standing, stale, for the whole
TTL. The list held the base table, select_related targets, forward filter
joins and prefetch targets — and nothing else:

* the inner table of an ``Exists``/``NotExists`` filter, and so of every
  condition across a reverse relation, which is one;
* the table of a ``field__in=<QuerySet>`` or ``Subquery`` value, in a keyword
  condition or inside a Q;
* the tables an annotation's ``Subquery`` reads;
* whatever a ``where_raw()`` fragment or a ``with_cte()`` body reads, which
  the cache cannot see into — such a query was cached anyway.

Three writers never moved a version at all: ``M2MManager.add/remove/clear/
set`` write the junction a cached prefetch reads, and ``loaddata`` writes with
raw INSERT/UPDATE, which raise no save signal. And the shared version counters
lived in ``hyper_cache`` beside the values: ``DatabaseCache.clear()`` (and the
retention sweep, and a crash of that UNLOGGED table) deleted them, the next
writes numbered 1, 2, … from zero, and a process that had already read a
higher number kept computing the key of the rows it cached before the writes.

What this proves, for each dependency: the repeated query is a cache HIT (the
same object comes back); a write to the dependency table through the ORM makes
the next call answer the new rows, matching a plain SQL oracle. A raw fragment
that declares no tables is not cached at all, and one that declares them is
cached and follows writes to them. The shared counters survive
``DatabaseCache.clear()`` and keep rising.

Measured peak RSS: 70 MB.

# hyper-test: db_isolated
"""

import asyncio
from typing import ClassVar

from hyperdjango.cache import QUERY_CACHE_VERSIONS_TABLE
from hyperdjango.database import Database, set_db
from hyperdjango.database_cache import DatabaseCache
from hyperdjango.expressions import Exists, OuterRef, Q, Subquery
from hyperdjango.fixtures import loaddata
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, ManyToManyField, Model, create_table_for_model
from hyperdjango.query_cache import (
    configure_query_cache,
    get_query_cache,
    set_query_cache,
)
from hyperdjango.query_cache_versions import DatabaseCacheEntry, QueryCacheVersion
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
TTL = 600


class DpPublisher(TimestampMixin, Model):
    class Meta:
        table = "dp_publishers"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=40)


class DpAuthor(TimestampMixin, Model):
    class Meta:
        table = "dp_authors"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=40)
    publisher_id: int | None = Field(foreign_key=DpPublisher, default=None)


class DpTag(TimestampMixin, Model):
    class Meta:
        table = "dp_tags"

    id: int = Field(primary_key=True, auto=True)
    label: str = Field(max_length=40)


class DpBook(TimestampMixin, Model):
    class Meta:
        table = "dp_books"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=40)
    author_id: int | None = Field(foreign_key=DpAuthor, default=None)
    tags: ClassVar = ManyToManyField(DpTag)


ALL_MODELS = (DpPublisher, DpAuthor, DpTag, DpBook)


async def seed(db) -> dict[str, int]:
    junction = DpBook.__dict__["tags"]
    await db.execute(f"DROP TABLE IF EXISTS {junction._junction_table} CASCADE")
    for model in reversed(ALL_MODELS):
        await db.execute(f"DROP TABLE IF EXISTS {model._meta.table} CASCADE")
    for model in ALL_MODELS:
        await create_table_for_model(model, db=db, drop=True)
    await db.execute(junction.create_table_sql)
    ids: dict[str, int] = {}
    p1 = await DpPublisher(name="p1").save()
    ids["p1"] = p1.id
    for name in ("ann", "bob"):
        a = await DpAuthor(name=name, publisher_id=p1.id).save()
        ids[name] = a.id
    b = await DpBook(title="first", author_id=ids["ann"]).save()
    ids["first"] = b.id
    t = await DpTag(label="red").save()
    ids["red"] = t.id
    return ids


async def titles(qs) -> list[str]:
    return sorted(b.title for b in await qs.all())


async def names(qs) -> list[str]:
    return sorted(a.name for a in await qs.all())


async def follows(label: str, qs, read, write, oracle) -> None:
    """Cache ``qs``, prove the repeat is a hit, write, prove the next read is fresh."""
    first = await qs.all()
    again = await qs.all()
    check(f"{label}: the repeat is a cache hit", again is first)
    await write()
    fresh = await read(qs)
    want = await oracle()
    check(f"{label}: a write to the dependency is seen", fresh == want, (fresh, want))


async def test_dependencies(db, ids: dict[str, int]) -> None:
    print("[1] a two-hop forward traversal")

    async def rename_publisher():
        await DpPublisher.objects.filter(id=ids["p1"]).update(name="p1-renamed")

    async def oracle_books_by_p1():
        rows = await db.query(
            "SELECT b.title FROM dp_books b JOIN dp_authors a ON a.id = b.author_id "
            "JOIN dp_publishers p ON p.id = a.publisher_id WHERE p.name = $1",
            "p1",
        )
        return sorted(r["title"] for r in rows)

    await follows(
        "author__publisher__name",
        DpBook.objects.cache(TTL).filter(author__publisher__name="p1"),
        titles,
        rename_publisher,
        oracle_books_by_p1,
    )
    await DpPublisher.objects.filter(id=ids["p1"]).update(name="p1")

    print("[2] a condition across a reverse relation")

    async def add_bob_book():
        await DpBook(title="second", author_id=ids["bob"]).save()

    async def oracle_authors_with_second():
        rows = await db.query(
            "SELECT a.name FROM dp_authors a WHERE EXISTS (SELECT 1 FROM dp_books b "
            "WHERE b.author_id = a.id AND b.title = $1)",
            "second",
        )
        return sorted(r["name"] for r in rows)

    await follows(
        "dpbook__title",
        DpAuthor.objects.cache(TTL).filter(dpbook__title="second"),
        names,
        add_bob_book,
        oracle_authors_with_second,
    )

    print("[3] a positional Exists and an exclude(Exists)")

    async def add_third():
        await DpBook(title="third", author_id=ids["ann"]).save()

    async def oracle_without_third():
        rows = await db.query(
            "SELECT a.name FROM dp_authors a WHERE NOT EXISTS (SELECT 1 FROM "
            "dp_books b WHERE b.author_id = a.id AND b.title = $1)",
            "third",
        )
        return sorted(r["name"] for r in rows)

    await follows(
        "exclude(Exists(...))",
        DpAuthor.objects.cache(TTL).exclude(
            Exists(DpBook.objects.filter(author_id=OuterRef("id"), title="third"))
        ),
        names,
        add_third,
        oracle_without_third,
    )

    print("[4] field__in=<QuerySet>, Subquery, and a QuerySet inside a Q")

    async def rename_bob():
        await DpAuthor.objects.filter(id=ids["bob"]).update(name="zed")

    async def oracle_books_by_zed():
        rows = await db.query(
            "SELECT b.title FROM dp_books b WHERE b.author_id IN "
            "(SELECT id FROM dp_authors WHERE name = $1)",
            "zed",
        )
        return sorted(r["title"] for r in rows)

    await follows(
        "author_id__in=<QuerySet>",
        DpBook.objects.cache(TTL).filter(
            author_id__in=DpAuthor.objects.filter(name="zed").values("id")
        ),
        titles,
        rename_bob,
        oracle_books_by_zed,
    )
    await DpAuthor.objects.filter(id=ids["bob"]).update(name="bob")

    async def rename_bob_yan():
        await DpAuthor.objects.filter(id=ids["bob"]).update(name="yan")

    async def oracle_books_by_yan():
        rows = await db.query(
            "SELECT b.title FROM dp_books b WHERE b.author_id IN "
            "(SELECT id FROM dp_authors WHERE name = $1) OR b.title = $2",
            "yan",
            "none",
        )
        return sorted(r["title"] for r in rows)

    await follows(
        "Q(author_id__in=Subquery(...))",
        DpBook.objects.cache(TTL).filter(
            Q(author_id__in=Subquery(DpAuthor.objects.filter(name="yan").values("id")))
            | Q(title="none")
        ),
        titles,
        rename_bob_yan,
        oracle_books_by_yan,
    )
    await DpAuthor.objects.filter(id=ids["bob"]).update(name="bob")

    print("[5] an annotation's subquery")
    annotated = DpAuthor.objects.cache(TTL).annotate(
        pub=Subquery(DpPublisher.objects.filter(id=ids["p1"]).values("name"))
    )

    async def pubs(qs):
        return sorted({a.pub for a in await qs.all()})

    async def rename_publisher_again():
        await DpPublisher.objects.filter(id=ids["p1"]).update(name="p1-again")

    async def oracle_pub():
        return [
            await db.query_val(
                "SELECT name FROM dp_publishers WHERE id = $1", ids["p1"]
            )
        ]

    await follows(
        "annotate(Subquery(...))",
        annotated,
        pubs,
        rename_publisher_again,
        oracle_pub,
    )

    print("[6] raw SQL is cached only when it declares what it reads")
    raw = DpAuthor.objects.cache(TTL).where_raw(
        "id IN (SELECT author_id FROM dp_books WHERE title = {idx})", "fourth"
    )
    first = await raw.all()
    again = await raw.all()
    check("undeclared where_raw: not cached", again is not first)
    check(
        "undeclared where_raw: _get_involved_tables is None",
        raw._get_involved_tables() is None,
    )
    declared = DpAuthor.objects.cache(TTL).where_raw(
        "id IN (SELECT author_id FROM dp_books WHERE title = {idx})",
        "fourth",
        tables=("dp_books",),
    )

    async def add_fourth():
        await DpBook(title="fourth", author_id=ids["bob"]).save()

    async def oracle_fourth():
        rows = await db.query(
            "SELECT a.name FROM dp_authors a WHERE id IN "
            "(SELECT author_id FROM dp_books WHERE title = $1)",
            "fourth",
        )
        return sorted(r["name"] for r in rows)

    await follows("declared where_raw", declared, names, add_fourth, oracle_fourth)

    cte_body = "SELECT author_id FROM dp_books WHERE title = {idx}"
    undeclared_cte = (
        DpAuthor.objects.cache(TTL)
        .with_cte("hits", cte_body, "fifth")
        .where_raw("id IN (SELECT author_id FROM hits)", tables=())
    )
    first = await undeclared_cte.all()
    check("undeclared with_cte: not cached", await undeclared_cte.all() is not first)
    declared_cte = (
        DpAuthor.objects.cache(TTL)
        .with_cte("hits", cte_body, "fifth", tables=("dp_books",))
        .where_raw("id IN (SELECT author_id FROM hits)", tables=())
    )

    async def add_fifth():
        await DpBook(title="fifth", author_id=ids["ann"]).save()

    async def oracle_fifth():
        rows = await db.query(
            "SELECT a.name FROM dp_authors a WHERE id IN "
            "(SELECT author_id FROM dp_books WHERE title = $1)",
            "fifth",
        )
        return sorted(r["name"] for r in rows)

    await follows("declared with_cte", declared_cte, names, add_fifth, oracle_fifth)

    print("[7] many-to-many writes move the junction's version")
    book = await DpBook.objects.get(id=ids["first"])
    tag = await DpTag.objects.get(id=ids["red"])

    prefetched = (
        DpBook.objects.cache(TTL).filter(id=ids["first"]).prefetch_related("tags")
    )

    async def labels(qs):
        return [sorted(t.label for t in await b.tags.all()) for b in await qs.all()]

    junction = DpBook.__dict__["tags"]

    async def oracle_labels():
        rows = await db.query(
            f"SELECT t.label FROM dp_tags t JOIN {junction._junction_table} j "
            f"ON j.{junction._target_col} = t.id "
            f"WHERE j.{junction._source_col} = $1",
            ids["first"],
        )
        return [sorted(r["label"] for r in rows)]

    async def add_tag():
        await book.tags.add(tag)

    await follows("M2M add", prefetched, labels, add_tag, oracle_labels)

    async def remove_tag():
        await book.tags.remove(tag)

    await follows("M2M remove", prefetched, labels, remove_tag, oracle_labels)

    async def set_tag():
        await book.tags.set([tag])

    await follows(
        "M2M set (in a transaction)", prefetched, labels, set_tag, oracle_labels
    )

    async def clear_tags():
        await book.tags.clear()

    await follows("M2M clear", prefetched, labels, clear_tags, oracle_labels)

    print("[8] loaddata moves the version of every table it wrote")
    everyone = DpAuthor.objects.cache(TTL).order_by("id")

    async def load_author():
        result = await loaddata(
            [
                {
                    "model": "dp_authors",
                    "fields": {"name": "loaded", "publisher_id": None},
                }
            ],
            db=db,
        )
        check("loaddata created the row", result.created == 1, result)

    async def oracle_everyone():
        rows = await db.query("SELECT name FROM dp_authors")
        return sorted(r["name"] for r in rows)

    await follows("loaddata", everyone, names, load_author, oracle_everyone)


async def test_shared_counters(db) -> None:
    print("[9] the shared version counters survive DatabaseCache.clear()")
    backend = DatabaseCache(db, default_ttl=TTL)
    await create_table_for_model(DatabaseCacheEntry, db=db)
    await create_table_for_model(QueryCacheVersion, db=db, drop=True)
    original = get_query_cache()
    configure_query_cache(backend=backend, default_ttl=TTL)
    try:
        qs = DpTag.objects.cache(TTL).order_by("id")
        await DpTag(label="one").save()
        await DpTag(label="two").save()
        first = await qs.all()
        check("shared backend: the repeat is a hit", await qs.all() is first)
        before = await db.query_val(
            f"SELECT version FROM {QUERY_CACHE_VERSIONS_TABLE} WHERE slot LIKE $1",
            "%dp_tags",
        )
        await backend.clear()
        await backend.cleanup()
        after_clear = await db.query_val(
            f"SELECT version FROM {QUERY_CACHE_VERSIONS_TABLE} WHERE slot LIKE $1",
            "%dp_tags",
        )
        check(
            "clear() and cleanup() leave the counter",
            before is not None and after_clear == before,
            (before, after_clear),
        )
        await DpTag(label="three").save()
        fresh = sorted(t.label for t in await qs.all())
        rows = await db.query("SELECT label FROM dp_tags")
        check(
            "a write after clear() is seen (the counter kept rising)",
            fresh == sorted(r["label"] for r in rows) and "three" in fresh,
            fresh,
        )
    finally:
        set_query_cache(original)


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    configure_query_cache(default_ttl=TTL)
    try:
        ids = await seed(db)
        await test_dependencies(db, ids)
        await test_shared_counters(db)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
