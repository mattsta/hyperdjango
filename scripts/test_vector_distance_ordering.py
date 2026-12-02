"""A nearest-neighbour search is an ordering by a vector distance expression.

What was wrong. ``filter(embedding__nearest=(vec, "cosine"))`` was a lookup
whose docstring promised an ORDER BY "via _vector_order", but nothing ever
read that name: the lookup compiled to the WHERE term
``embedding <=> $1::vector IS NOT NULL``, which is true for every row, and the
statement carried no ordering. A caller asking for the k nearest articles got
k arbitrary ones, in heap order, with nothing to say so. A condition can only
keep or drop rows; "nearest" is an ORDER BY plus a LIMIT, which no WHERE term
can express. And with no expression that renders a vector distance, a service
that needed the distance as a score (semantic_search) kept its searches as
hand-written SQL.

What the platform does now. ``hyperdjango.postgres`` has ``CosineDistance``,
``L2Distance``, ``MaxInnerProduct`` and ``L1Distance`` expressions, each
rendering exactly the operator of one pgvector index opclass, with the query
vector bound as one parameter:
``annotate(distance=CosineDistance("embedding", v)).order_by("distance")``.
``__nearest`` is no longer a lookup, and a key using it is refused by name when
the filter is written, with the expression to use instead.

What this proves, against a live pgvector table: each distance returns rows in
true distance order (checked against the distances computed in Python from the
stored vectors) and the value it annotates is that distance; it composes with
filter() and limit(); two searches in a row with different vectors each get
their own ordering (the shared compiled statement binds each vector); an index
built with ``vector_cosine_ops`` serves ``CosineDistance`` ordering (EXPLAIN
with sequential scans priced out names the HNSW index) and does not serve
``L2Distance``, whose operator is another opclass's; ``__nearest`` and an
expression passed to ``order_by()`` are refused naming the replacement; and a
query vector pgvector would refuse (empty, NaN, too long) is refused by name
before it is sent.

# hyper-test: db_isolated
# hyper-test-isolation: database
"""

import asyncio
import math

from hyperdjango._hyperdjango_native import _db_register_vector

from hyperdjango.database import Database, set_db
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, VectorField, create_table_for_model
from hyperdjango.postgres import (
    VECTOR_MAX_DIMENSIONS,
    CosineDistance,
    L1Distance,
    L2Distance,
    MaxInnerProduct,
)
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

ROWS = 120
K = 7


class VdPoint(TimestampMixin, Model):
    """Unindexed, so every ordering is exact (an HNSW scan is approximate)."""

    class Meta:
        table = "vd_points"

    id: int = Field(primary_key=True, auto=True)
    cohort: str = Field(default="a")
    embedding: list[float] = VectorField(dimensions=3, index=False)


class VdIndexed(TimestampMixin, Model):
    class Meta:
        table = "vd_indexed"

    id: int = Field(primary_key=True, auto=True)
    embedding: list[float] = VectorField(
        dimensions=3, index_type="hnsw", index_ops="vector_cosine_ops"
    )


def _vec(i: int) -> list[float]:
    return [math.cos(i * 0.7) + 1.5, math.sin(i * 1.3), (i % 11) / 11 - 0.4]


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return 1.0 - dot / (na * nb)


def _l2(a: list[float], b: list[float]) -> float:
    return math.sqrt(sum((x - y) ** 2 for x, y in zip(a, b, strict=True)))


def _neg_ip(a: list[float], b: list[float]) -> float:
    return -sum(x * y for x, y in zip(a, b, strict=True))


def _l1(a: list[float], b: list[float]) -> float:
    return sum(abs(x - y) for x, y in zip(a, b, strict=True))


async def _plan(db: Database, sql: str, params: list[object]) -> str:
    async with db.transaction():
        await db.execute("SET LOCAL enable_seqscan = off")
        rows = await db.query_tuples(f"EXPLAIN {sql}", *params)
    return "\n".join(r[0] for r in rows)


async def _stored(cohort: str | None) -> dict[int, list[float]]:
    qs = (
        VdPoint.objects.order_by("id")
        if cohort is None
        else VdPoint.objects.filter(cohort=cohort)
    )
    rows = await qs.values("id", "embedding").all()
    return {r["id"]: list(r["embedding"]) for r in rows}


async def test_each_distance_orders_truly(query: list[float]) -> None:
    stored = await _stored(None)
    for expr_cls, fn in (
        (CosineDistance, _cosine),
        (L2Distance, _l2),
        (MaxInnerProduct, _neg_ip),
        (L1Distance, _l1),
    ):
        name = expr_cls.__name__
        rows = (
            await VdPoint.objects.annotate(distance=expr_cls("embedding", query))
            .order_by("distance", "id")
            .limit(K)
            .values("id", "distance")
            .all()
        )
        expected = sorted(stored, key=lambda pk: (fn(stored[pk], query), pk))[:K]
        got = [r["id"] for r in rows]
        check(f"{name}: the k nearest, nearest first", got == expected, (got, expected))
        diffs = [abs(r["distance"] - fn(stored[r["id"]], query)) for r in rows]
        check(f"{name}: the annotated value is the distance", max(diffs) < 1e-4, diffs)


async def test_composes_with_filter_and_limit(query: list[float]) -> None:
    stored = await _stored("b")
    rows = (
        await VdPoint.objects.filter(cohort="b")
        .annotate(distance=CosineDistance("embedding", query))
        .order_by("distance", "id")
        .limit(3)
        .values("id", "cohort")
        .all()
    )
    expected = sorted(stored, key=lambda pk: (_cosine(stored[pk], query), pk))[:3]
    check(
        "filter + distance ordering + limit: the cohort's 3 nearest",
        [r["id"] for r in rows] == expected and {r["cohort"] for r in rows} == {"b"},
        (rows, expected),
    )


async def test_each_search_binds_its_own_vector() -> None:
    stored = await _stored(None)
    for query in ([1.0, 0.0, 0.0], [0.0, -1.0, 0.2], [0.1, 0.9, -0.5]):
        rows = (
            await VdPoint.objects.annotate(d=CosineDistance("embedding", query))
            .order_by("d", "id")
            .limit(1)
            .values("id")
            .all()
        )
        best = min(stored, key=lambda pk: (_cosine(stored[pk], query), pk))
        check(f"a repeated statement answers {query}", rows[0]["id"] == best, rows)


async def test_the_matching_opclass_index_serves_the_ordering(db: Database) -> None:
    await create_table_for_model(VdIndexed, db=db, drop=True)
    query = [0.3, 0.2, 0.1]
    cosine = (
        VdIndexed.objects.annotate(d=CosineDistance("embedding", query))
        .order_by("d")
        .limit(5)
        .to_sql()
    )
    plan = await _plan(db, cosine.sql, cosine.params)
    check(
        "CosineDistance ordering is an index scan of the cosine HNSW index",
        "Index Scan using idx_vd_indexed_embedding" in plan,
        plan,
    )
    l2 = (
        VdIndexed.objects.annotate(d=L2Distance("embedding", query))
        .order_by("d")
        .limit(5)
        .to_sql()
    )
    plan = await _plan(db, l2.sql, l2.params)
    check(
        "L2Distance is another opclass's operator: the cosine index is not used",
        "idx_vd_indexed_embedding" not in plan,
        plan,
    )


def test_nearest_is_refused_with_the_replacement() -> None:
    try:
        VdPoint.objects.filter(embedding__nearest=([1.0, 0.0, 0.0], "cosine"))
    except ValueError as exc:
        text = str(exc)
        check(
            "__nearest is refused naming the distance ordering",
            "'nearest' is not a lookup" in text and "CosineDistance" in text,
            text,
        )
    else:
        check("__nearest is refused", False, "accepted")
    try:
        VdPoint.objects.order_by(CosineDistance("embedding", [1.0, 0.0, 0.0]))
    except TypeError as exc:
        check("order_by(expression) names annotate", "annotate(" in str(exc), exc)
    else:
        check("order_by(expression) is refused", False, "accepted")


def test_unsendable_vectors_are_refused() -> None:
    cases: list[tuple[str, list[float]]] = [
        ("empty", []),
        ("NaN", [1.0, math.nan]),
        ("infinite", [math.inf, 0.0]),
        ("one over pgvector's limit", [0.0] * (VECTOR_MAX_DIMENSIONS + 1)),
    ]
    for label, vector in cases:
        try:
            CosineDistance("embedding", vector)
        except ValueError as exc:
            check(f"{label} vector refused by name", "CosineDistance" in str(exc), exc)
        else:
            check(f"{label} vector refused", False, "accepted")
    at_limit = CosineDistance("embedding", [0.5] * VECTOR_MAX_DIMENSIONS)
    check(
        "a vector at pgvector's limit is accepted",
        at_limit.literal.count(",") == VECTOR_MAX_DIMENSIONS - 1,
    )
    sql, params = CosineDistance("embedding", [0.1, 2, -3.25]).as_sql(2)
    check(
        "one bound parameter, the exact floats",
        sql == '("embedding" <=> $3::vector)' and params == ["[0.1,2.0,-3.25]"],
        (sql, params),
    )


async def run() -> None:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    await db.execute("CREATE EXTENSION IF NOT EXISTS vector")
    _db_register_vector(db._pool_handle)
    await create_table_for_model(VdPoint, db=db, drop=True)
    await VdPoint.objects.bulk_create(
        [VdPoint(cohort="ab"[i % 2], embedding=_vec(i)) for i in range(ROWS)]
    )
    await test_each_distance_orders_truly([0.9, 0.1, -0.3])
    await test_each_distance_orders_truly([-0.2, 0.7, 0.4])
    await test_composes_with_filter_and_limit([0.5, 0.5, 0.0])
    await test_each_search_binds_its_own_vector()
    await test_the_matching_opclass_index_serves_the_ordering(db)
    test_nearest_is_refused_with_the_replacement()
    test_unsendable_vectors_are_refused()
    await db.disconnect()


def main() -> bool:
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
