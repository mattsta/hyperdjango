"""A model's full-text index and its search query come from one declaration.

What was wrong. A service wrote its search index in ``Meta.indexes`` as an
expression string and its search query in a handler as another. PostgreSQL
uses an expression index only for a query stating the identical expression,
so the two had to be kept equal by hand, and they were not: hypernews indexed
``to_tsvector('english', title) || to_tsvector('english', COALESCE(text, ''))``
and queried ``to_tsvector('english', title) || to_tsvector('english', text)``,
and hyperticket indexed ``to_tsvector('english', title || ' ' || description)``
and queried the per-column ``SearchVector`` form. Both searches read every row;
nothing reported it, because a sequential scan returns the same rows.

What the platform does now. ``Meta.search = SearchSpec(fields=..., weights=...,
config=...)`` is the one declaration: the GIN index ``hyper setup`` creates
(``idx_<table>_search``) and the condition ``QuerySet.search()`` filters by are
both rendered from the spec's one vector.

What this proves. The spec's index is among the model's indexes and exists in
the database as a GIN index; ``search()`` returns exactly the matching rows,
ranks a title (weight A) hit above a body hit, reads ``websearch`` syntax, and
negates under ``exclude()``. The detector: with sequential scans priced out,
EXPLAIN of the ``search()`` query uses the spec's index, while the drifted
expression hypernews used (no ``COALESCE``) does not — so a query and an index
that disagree are told apart. A spec naming a missing column, and ``search()``
on a model with no spec, are refused by name.

The trigram (fuzzy) part. A search box meets misspellings, and the services
that wanted fuzzy matching wrote it by hand next to the full-text query —
hyperticket ORed ``similarity("title", q) > 0.15`` into a raw WHERE beside a
``gin_trgm_ops`` index that expression can never use (pg_trgm indexes serve
its operators, not the function), and ranked by ``ts_rank`` alone, so every
fuzzy hit sorted last in arbitrary order. ``SearchSpec(trigram=(...),
trigram_threshold=...)`` now declares the fuzzy columns: ``hyper setup``
creates one ``gin_trgm_ops`` index per column (and the ``pg_trgm``
extension), and a plain-mode ``search()`` matches the full-text document OR a
trigram column word-similar to the text (``%>``, the operator the index
serves, plus the declared bound), ranked by ``ts_rank`` plus the similarity.
Proven here: a misspelt search finds the row by its title and nothing
unrelated; the score orders an exact title word, then a misspelt title word,
then a body-only word; ``websearch`` stays exact; EXPLAIN of the fuzzy search
uses both the full-text and the trigram index while the hand-written
``similarity() > x`` form uses no trigram index; the score's columns are
bound to their table beside a join that has a column of the same name; the
model requires ``pg_trgm``; and a threshold the index cannot honour, a
trigram column that does not exist, and a bare string for ``trigram`` are
refused by name.

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango.database import Database, set_db
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    Field,
    Model,
    create_table_for_model,
    model_required_extensions,
)
from hyperdjango.postgres import SearchSpec
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()


class SsArticle(TimestampMixin, Model):
    class Meta:
        table = "ss_articles"
        search = SearchSpec(fields=("title", "body"), weights={"title": "A"})

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(default="")
    body: str | None = Field(default=None)


class SsQueue(TimestampMixin, Model):
    """A joined table that also has a ``title`` column."""

    class Meta:
        table = "ss_queues"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(default="")


class SsTicket(TimestampMixin, Model):
    class Meta:
        table = "ss_tickets"
        search = SearchSpec(
            fields=("title", "body"), weights={"title": "A"}, trigram=("title",)
        )

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(default="")
    body: str = Field(default="")
    queue_id: int = Field(foreign_key=SsQueue)


class SsPlain(TimestampMixin, Model):
    class Meta:
        table = "ss_plain"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(default="")


async def _plan(db: Database, sql: str, *params: object) -> str:
    """The plan of ``sql`` with sequential scans priced out, so an index the
    planner CAN use is the one it picks."""
    async with db.transaction():
        await db.execute("SET LOCAL enable_seqscan = off")
        rows = await db.query_tuples(f"EXPLAIN {sql}", *params)
    return "\n".join(r[0] for r in rows)


async def test_search_on_a_declared_model(db: Database) -> None:
    await create_table_for_model(SsArticle, db=db, drop=True)
    names = [i.name for i in SsArticle._meta.indexes]
    check("the spec's index is the model's", "idx_ss_articles_search" in names, names)
    rows = await db.query_tuples(
        "SELECT indexdef FROM pg_indexes WHERE schemaname = current_schema() "
        "AND indexname = 'idx_ss_articles_search'"
    )
    check(
        "hyper setup created it as a GIN index",
        len(rows) == 1 and "USING gin" in rows[0][0],
        rows,
    )
    for title, body in (
        ("Python packaging", "wheels and sdists"),
        ("Rust ownership", "a python binding with pyo3"),
        ("Go modules", None),
        ("Django forms", "python web framework"),
    ):
        await SsArticle(title=title, body=body).save()

    hits = await SsArticle.objects.search("python").order_by("-rank", "id").all()
    titles = [a.title for a in hits]
    check(
        "search returns exactly the rows that mention the word",
        sorted(titles) == ["Django forms", "Python packaging", "Rust ownership"],
        titles,
    )
    check(
        "a title hit (weight A) ranks above a body hit",
        titles[0] == "Python packaging",
        [(a.title, a.rank) for a in hits],
    )
    web = await SsArticle.objects.search("python -rust", mode="websearch").all()
    check(
        "websearch syntax is read",
        sorted(a.title for a in web) == ["Django forms", "Python packaging"],
        [a.title for a in web],
    )
    spec = SsArticle._meta.search
    rest = await SsArticle.objects.exclude(spec.matches("python")).all()
    check(
        "exclude() negates the match",
        [a.title for a in rest] == ["Go modules"],
        [a.title for a in rest],
    )

    compiled = SsArticle.objects.search("python").to_sql()
    plan = await _plan(db, compiled.sql, *compiled.params)
    check(
        "EXPLAIN of search() uses the spec's index",
        "idx_ss_articles_search" in plan,
        plan,
    )
    drifted = await _plan(
        db,
        "SELECT id FROM ss_articles WHERE (to_tsvector('english', title) || "
        "to_tsvector('english', body)) @@ plainto_tsquery('english', $1)",
        "python",
    )
    check(
        "a query stating a different expression cannot use it",
        "idx_ss_articles_search" not in drifted,
        drifted,
    )


async def test_trigram_part(db: Database) -> None:
    await create_table_for_model(SsQueue, db=db, drop=True)
    await create_table_for_model(SsTicket, db=db, drop=True)
    check(
        "a trigram spec requires pg_trgm",
        "pg_trgm" in model_required_extensions(SsTicket),
        model_required_extensions(SsTicket),
    )
    rows = await db.query_tuples(
        "SELECT indexdef FROM pg_indexes WHERE schemaname = current_schema() "
        "AND indexname = 'idx_ss_tickets_trgm_title'"
    )
    check(
        "hyper setup created the trigram index as gin_trgm_ops",
        len(rows) == 1 and "USING gin" in rows[0][0] and "gin_trgm_ops" in rows[0][0],
        rows,
    )
    queue = SsQueue(title="Cannot reset password after upgrade")
    await queue.save()
    ids: dict[str, int] = {}
    for key, title, body in (
        ("exact", "Cannot reset password after upgrade", "the reset link expired"),
        ("typo", "Pasword expiry notice", "sent every ninety days"),
        ("body", "Billing export shows wrong totals", "the password field is blank"),
        ("other", "Login page returns 500 error", "after the deploy"),
    ):
        ticket = SsTicket(title=title, body=body, queue_id=queue.id)
        await ticket.save()
        ids[key] = ticket.id
    names = {v: k for k, v in ids.items()}

    fuzzy = await SsTicket.objects.search("pasword").order_by("-rank", "id").all()
    found = [names[t.id] for t in fuzzy]
    check(
        "a misspelt search finds the title by word similarity, nothing unrelated",
        sorted(found) == ["exact", "typo"],
        found,
    )
    ranked = await SsTicket.objects.search("password").order_by("-rank", "id").all()
    order = [names[t.id] for t in ranked]
    check(
        "the score orders an exact title word, a misspelt title word, a body word",
        order == ["exact", "typo", "body"],
        [(names[t.id], t.rank) for t in ranked],
    )
    web = await SsTicket.objects.search("pasword", mode="websearch").all()
    check(
        "websearch is an exact full-text match (no fuzzy part)",
        [names[t.id] for t in web] == ["typo"],
        [names[t.id] for t in web],
    )
    joined = (
        await SsTicket.objects.join_related(queue="queue_id")
        .search("pasword")
        .order_by("-rank", "id")
        .all()
    )
    check(
        "beside a join with its own title column the score reads the ticket's",
        [names[t.id] for t in joined] == [names[t.id] for t in fuzzy]
        and [t.rank for t in joined] == [t.rank for t in fuzzy],
        [(names[t.id], t.rank) for t in joined],
    )

    compiled = SsTicket.objects.search("pasword").to_sql()
    plan = await _plan(db, compiled.sql, *compiled.params)
    check(
        "EXPLAIN of the fuzzy search uses the full-text and the trigram index",
        "idx_ss_tickets_search" in plan and "idx_ss_tickets_trgm_title" in plan,
        plan,
    )
    drifted = await _plan(
        db,
        "SELECT id FROM ss_tickets WHERE similarity(title, $1) > 0.15",
        "pasword",
    )
    check(
        "the hand-written similarity() > x form cannot use the trigram index",
        "idx_ss_tickets_trgm_title" not in drifted,
        drifted,
    )


def test_refusals() -> None:
    refused = ""
    try:

        class _Missing(TimestampMixin, Model):
            class Meta:
                table = "ss_missing"
                search = SearchSpec(fields=("title", "nope"))

            id: int = Field(primary_key=True, auto=True)
            title: str = Field(default="")

    except TypeError as exc:
        refused = str(exc)
    check("a spec naming a missing column is refused", "'nope'" in refused, refused)
    try:
        SsPlain.objects.search("x")
        refused = ""
    except TypeError as exc:
        refused = str(exc)
    check(
        "search() on a model with no spec is refused",
        "declares no Meta.search" in refused,
        refused,
    )
    bad_weight = ""
    try:
        SearchSpec(fields=("title",), weights={"title": "E"})
    except ValueError as exc:
        bad_weight = str(exc)
    check("a weight outside A-D is refused", "A, B, C or D" in bad_weight, bad_weight)
    low = ""
    try:
        SearchSpec(fields=("title",), trigram=("title",), trigram_threshold=0.3)
    except ValueError as exc:
        low = str(exc)
    check(
        "a threshold the trigram index cannot honour is refused by name",
        "word_similarity_threshold" in low,
        low,
    )
    bare = ""
    try:
        SearchSpec(fields=("title",), trigram="title")
    except TypeError as exc:
        bare = str(exc)
    check("a bare string for trigram is refused", "tuple of column" in bare, bare)
    missing_trigram = ""
    try:

        class _MissingTrigram(TimestampMixin, Model):
            class Meta:
                table = "ss_missing_trgm"
                search = SearchSpec(fields=("title",), trigram=("nope",))

            id: int = Field(primary_key=True, auto=True)
            title: str = Field(default="")

    except TypeError as exc:
        missing_trigram = str(exc)
    check(
        "a trigram column that does not exist is refused",
        "'nope'" in missing_trigram,
        missing_trigram,
    )


async def run() -> None:
    db = Database(DB_URL)
    set_db(db)
    await db.connect()
    try:
        await test_search_on_a_declared_model(db)
        await test_trigram_part(db)
    finally:
        await db.disconnect()


def main() -> bool:
    test_refusals()
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
