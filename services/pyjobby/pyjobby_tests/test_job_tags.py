"""Job tags: the caller's OWN labels, as rows of ``jorb_tag``.

A tag exists so a job can be found by something the application means --
customer, tenant, region, batch -- rather than by something the platform
means. The database filters on it, so it is rows of its own table (key, kind,
the value in the typed column its kind names), never a field inside a JSON
document; ``admin_data`` stays the caller's free-form annotation nothing
filters on.

What has to hold, one class each below:

* what went in comes back out -- the same key -> value mapping, each value
  its own type (the string "1" and the integer 1 are different tags);
* every enqueue path writes the rows in the job's own statement, a fork
  copies them, and deleting a job deletes them;
* the filter is EXACT (tagged jobs, and only those, by id), AND across pairs;
* the filter is answered by ``jorb_tag_lookup_idx`` at scale, never by
  reading a table;
* the CLI filter, including how it fails.
"""

from __future__ import annotations

import json

import pytest
from hyperdjango.database import Database
from hyperdjango.db import IntegrityError
from hyperdjango.jobs import db
from hyperdjango.jobs.admin_api import AdminAPI
from hyperdjango.jobs.client import (
    ENQUEUE_SQL,
    ENQUEUE_TAGGED_SQL,
    JobClient,
    enqueue_statement,
)
from hyperdjango.jobs.enqueue_rules import (
    MAX_KEY_LENGTH,
    MAX_TAG_VALUE_LENGTH,
    MAX_TAGS,
    TagValue,
)
from hyperdjango.jobs.tags import SELECT_JOBS_WITH_TAGS, tags_filter_sql

from pyjobby_tests.utils.cli import run_cli
from pyjobby_tests.utils.plans import (
    assert_no_seq_scan,
    assert_reads_far_less_than_a_scan,
    buffers_in,
    heap_pages,
    plan_for,
    rows_removed_by_filter,
    seed_once,
    settle,
)

pytestmark = pytest.mark.asyncio

OK = "pyjobby_tests.dxe_jobs.OkJob"

# Enough rows that the planner has a real choice; below this a sequential
# scan genuinely IS the cheaper plan and a plan assertion proves nothing.
ROWS = 20_000

# One job in EVERY carries the tags a plan test searches for: ten jobs. Rare
# on purpose -- the probe's cost is per match (one index range, then a
# primary-key probe per job), so a large answer would make even the right
# plan read a fair share of a table this size.
EVERY = 2_000

# A value no ASCII-only round trip would survive by accident.
NON_ASCII = "Ünïcodé — 東京 — café"

INT64_MAX = 2**63 - 1
INT64_MIN = -(2**63)


async def tag_rows(database: Database, job_id: int) -> list[dict[str, TagValue]]:
    """The job's jorb_tag rows, column by column, in key order."""
    return [
        dict(row)
        for row in await database.query(
            """SELECT key, kind, text_value, int_value, float_value, bool_value
                 FROM jorb_tag WHERE job_id = $1 ORDER BY key""",
            job_id,
        )
    ]


async def tags_of_job(database: Database, job_id: int) -> dict[str, TagValue]:
    """The job's tags as a caller reads them (AdminAPI.get_job)."""
    job = await AdminAPI(database).get_job(job_id)
    assert job is not None, f"job {job_id} not found"
    tags: dict[str, TagValue] = job["tags"]
    return tags


def typed(tags: dict[str, TagValue]) -> list[tuple[str, type, TagValue]]:
    """A tag mapping with each value's exact type, so 1 != 1.0 != True."""
    return sorted((key, type(value), value) for key, value in tags.items())


class TestTagsRoundTrip:
    """What went in comes back out: same keys, same values, same TYPES."""

    TAGS: dict[str, TagValue] = {
        "customer": "acme",
        "region": NON_ASCII,
        "batch": 7,
        "ratio": 0.25,
        "reprocess": True,
        "skip": False,
        "note": None,
        "biggest": INT64_MAX,
        "smallest": INT64_MIN,
        "empty": "",
    }

    async def test_every_kind_survives_the_round_trip(self, client, unique_queue):
        job_id = await client.enqueue(OK, queue=unique_queue, tags=self.TAGS)

        assert typed(await tags_of_job(client.db, job_id)) == typed(self.TAGS)
        assert typed((await client.get_job(job_id)).tags) == typed(self.TAGS)

    async def test_each_value_is_in_the_column_its_kind_names(
        self, client, unique_queue
    ):
        job_id = await client.enqueue(
            OK,
            queue=unique_queue,
            tags={"t": "x", "i": 1, "f": 1.5, "b": True, "n": None},
        )

        assert await tag_rows(client.db, job_id) == [
            {
                "key": "b",
                "kind": "boolean",
                "text_value": None,
                "int_value": None,
                "float_value": None,
                "bool_value": True,
            },
            {
                "key": "f",
                "kind": "float",
                "text_value": None,
                "int_value": None,
                "float_value": 1.5,
                "bool_value": None,
            },
            {
                "key": "i",
                "kind": "integer",
                "text_value": None,
                "int_value": 1,
                "float_value": None,
                "bool_value": None,
            },
            {
                "key": "n",
                "kind": "null",
                "text_value": None,
                "int_value": None,
                "float_value": None,
                "bool_value": None,
            },
            {
                "key": "t",
                "kind": "text",
                "text_value": "x",
                "int_value": None,
                "float_value": None,
                "bool_value": None,
            },
        ]

    async def test_the_check_refuses_a_row_whose_value_is_not_its_kinds(
        self, client, unique_queue
    ):
        """jorb_tag_one_value: a writer that is not the platform's still
        cannot store an integer tag with its value in the text column."""
        job_id = await client.enqueue(OK, queue=unique_queue)

        with pytest.raises(IntegrityError, match="jorb_tag_one_value"):
            await client.db.execute(
                "INSERT INTO jorb_tag (job_id, key, kind, text_value) "
                "VALUES ($1, 'k', 'integer', '1')",
                job_id,
            )

    async def test_an_untagged_job_writes_no_rows(self, client, unique_queue):
        job_id = await client.enqueue(OK, queue=unique_queue)

        assert await tag_rows(client.db, job_id) == []
        assert await tags_of_job(client.db, job_id) == {}

    async def test_tags_are_copied_not_captured(self, client, unique_queue):
        """The stored rows are not a live view of the caller's dict."""
        tags: dict[str, TagValue] = {"customer": "acme"}
        job_id = await client.enqueue(OK, queue=unique_queue, tags=tags)
        tags["customer"] = "changed-after-enqueue"

        assert await tags_of_job(client.db, job_id) == {"customer": "acme"}

    async def test_tags_stay_out_of_the_job_row(self, client, unique_queue):
        """No jorb column holds them, and admin_data is the caller's own."""
        job_id = await client.enqueue(
            OK, queue=unique_queue, tags={"customer": "acme"}, max_attempts=3
        )

        row = await client.db.query_one("SELECT * FROM jorb WHERE id = $1", job_id)

        assert "tags" not in row
        assert row["admin_data"] == {}
        assert row["max_attempts"] == 3

    async def test_the_bounds_are_accepted_at_the_bound(self, client, unique_queue):
        tags: dict[str, TagValue] = {f"k{i}": i for i in range(MAX_TAGS - 1)}
        tags["x" * MAX_KEY_LENGTH] = "v" * MAX_TAG_VALUE_LENGTH
        job_id = await client.enqueue(OK, queue=unique_queue, tags=tags)

        assert await tags_of_job(client.db, job_id) == tags

    @pytest.mark.parametrize(
        "tags",
        [
            {"nested": {"a": 1}},
            {"listy": [1, 2]},
            {"": "empty key"},
            {7: "int key"},
            {f"k{i}": i for i in range(MAX_TAGS + 1)},
            {"x" * (MAX_KEY_LENGTH + 1): 1},
            {"long": "v" * (MAX_TAG_VALUE_LENGTH + 1)},
            {"huge": INT64_MAX + 1},
            {"tiny": INT64_MIN - 1},
        ],
        ids=[
            "nested",
            "list",
            "empty-key",
            "int-key",
            "too-many",
            "long-key",
            "long-value",
            "above-int64",
            "below-int64",
        ],
    )
    async def test_unstorable_tags_are_refused_at_enqueue(
        self, client, unique_queue, tags
    ):
        """A tag no row could hold, or no filter could name, is rejected.

        Accepting it would store something that no filter can ever find,
        which is worse than refusing it: the caller believes the job is
        labelled.
        """
        with pytest.raises(ValueError):
            await client.enqueue(OK, queue=unique_queue, tags=tags)
        assert await client.db.query_val("SELECT count(*) FROM jorb_tag") == 0


class TestEveryWriterWritesTheRows:
    """Each enqueue path writes the job's tags in the job's own statement."""

    async def test_enqueue_inside_a_committed_transaction(self, client, unique_queue):
        async with client.db.transaction():
            job_id = await client.enqueue(
                OK, queue=unique_queue, tags={"customer": "acme"}
            )

        assert await tags_of_job(client.db, job_id) == {"customer": "acme"}

    async def test_a_rolled_back_enqueue_leaves_no_rows(self, client, unique_queue):
        """The job and its tags are one write: neither survives the rollback."""
        with pytest.raises(RuntimeError, match="roll back"):
            async with client.db.transaction():
                await client.enqueue(OK, queue=unique_queue, tags={"customer": "acme"})
                raise RuntimeError("roll back")

        assert await client.db.query_val("SELECT count(*) FROM jorb_tag") == 0

    async def test_identified_enqueue_and_the_holder_keeps_its_tags(
        self, client, unique_queue
    ):
        key = f"{unique_queue}:identity"
        job_id, created = await client.enqueue_identified(
            OK, idempotency_key=key, queue=unique_queue, tags={"customer": "acme"}
        )
        again, created_again = await client.enqueue_identified(
            OK, idempotency_key=key, queue=unique_queue, tags={"customer": "globex"}
        )

        assert (created, created_again, again) == (True, False, job_id)
        assert await tags_of_job(client.db, job_id) == {"customer": "acme"}

    async def test_debounce_opens_with_its_tags_and_a_bounce_keeps_them(
        self, client, unique_queue
    ):
        key = f"{unique_queue}:debounce"
        job_id, opened = await client.debounce(
            OK,
            key=key,
            period_seconds=30.0,
            queue=unique_queue,
            tags={"customer": "acme"},
        )
        bounced, opened_again = await client.debounce(
            OK,
            key=key,
            period_seconds=30.0,
            queue=unique_queue,
            tags={"customer": "globex"},
        )

        assert (opened, opened_again, bounced) == (True, False, job_id)
        assert await tags_of_job(client.db, job_id) == {"customer": "acme"}

    async def test_a_batch_gives_each_job_its_own_tags(self, client, unique_queue):
        ids = await client.enqueue_batch(
            [
                ("x.A", {"n": 1}),
                ("x.B", {"n": 2}, {"tags": {"customer": "globex", "batch": 2}}),
                ("x.C", {"n": 3}, {"tags": {}}),
                ("x.D", {"n": 4}, {"tags": {"customer": "initech", "ok": True}}),
            ],
            queue=unique_queue,
            tags={"customer": "acme"},
        )

        assert [
            (await client.db.query_val("SELECT job_name FROM jorb WHERE id = $1", i))
            for i in ids
        ] == ["x.A", "x.B", "x.C", "x.D"]
        assert [await tags_of_job(client.db, i) for i in ids] == [
            {"customer": "acme"},
            {"customer": "globex", "batch": 2},
            {},
            {"customer": "initech", "ok": True},
        ]

    async def test_an_untagged_batch_writes_no_rows(self, client, unique_queue):
        ids = await client.enqueue_batch([("x.A", {}), ("x.B", {})], queue=unique_queue)

        assert len(ids) == 2
        assert await client.db.query_val("SELECT count(*) FROM jorb_tag") == 0

    async def test_the_scheduler_statement_is_the_client_statement(
        self, db_pool, unique_queue
    ):
        """The scheduler enqueues through enqueue_statement, as the client
        does: a row with tags writes them, a row without stays a bare INSERT."""
        untagged = JobClient.build_enqueue_row(OK, queue=unique_queue)
        tagged = JobClient.build_enqueue_row(OK, queue=unique_queue, tags={"k": "v"})

        assert enqueue_statement(untagged)[0] == ENQUEUE_SQL
        sql, params = enqueue_statement(tagged)
        assert sql == ENQUEUE_TAGGED_SQL
        job_id = await db_pool.query_val(sql, *params)
        assert await tags_of_job(db_pool, job_id) == {"k": "v"}

    async def test_a_fork_copies_the_tags(self, client, unique_queue):
        source = await client.enqueue(
            OK, queue=unique_queue, tags={"customer": "acme", "batch": 7}
        )

        fork = await db.fork_job(client.db, source)

        assert typed(await tags_of_job(client.db, fork["job_id"])) == typed(
            {"customer": "acme", "batch": 7}
        )
        assert await tags_of_job(client.db, source) == {"customer": "acme", "batch": 7}

    async def test_deleting_a_job_deletes_its_tags(self, client, unique_queue):
        kept = await client.enqueue(OK, queue=unique_queue, tags={"customer": "acme"})
        gone = await client.enqueue(OK, queue=unique_queue, tags={"customer": "acme"})

        assert (await client.delete_job(gone)).job_id == gone

        assert await tag_rows(client.db, gone) == []
        assert await tags_of_job(client.db, kept) == {"customer": "acme"}

    async def test_a_bulk_purge_takes_the_tags_with_it(self, client, unique_queue):
        """Retention deletes jobs in bulk; the cascade is the cleanup."""
        for n in range(5):
            await client.enqueue(OK, queue=unique_queue, tags={"n": n})

        await client.db.execute("DELETE FROM jorb WHERE queue = $1", unique_queue)

        assert await client.db.query_val("SELECT count(*) FROM jorb_tag") == 0


class TestTagFiltering:
    """Exactly the tagged jobs, by id -- never a count."""

    @pytest.fixture(autouse=True)
    async def jobs(self, client, unique_queue):
        """Three tagged jobs and one untagged one, all in the same queue."""
        self.acme = await client.enqueue(
            OK, queue=unique_queue, tags={"customer": "acme", "region": "eu"}
        )
        self.acme_us = await client.enqueue(
            OK, queue=unique_queue, tags={"customer": "acme", "region": "us"}
        )
        self.globex = await client.enqueue(
            OK, queue=unique_queue, tags={"customer": "globex", "region": "eu"}
        )
        self.untagged = await client.enqueue(OK, queue=unique_queue)

    async def test_filter_returns_exactly_the_tagged_jobs(
        self, db_connection, unique_queue
    ):
        api = AdminAPI(db_connection)

        jobs = await api.list_jobs(queue=unique_queue, tags={"customer": "acme"})

        assert {j["id"] for j in jobs} == {self.acme, self.acme_us}

    async def test_another_customers_tag_is_excluded(self, db_connection, unique_queue):
        api = AdminAPI(db_connection)

        jobs = await api.list_jobs(queue=unique_queue, tags={"customer": "globex"})

        assert {j["id"] for j in jobs} == {self.globex}

    async def test_repeated_tags_intersect(self, db_connection, unique_queue):
        """Two pairs mean AND, not OR."""
        api = AdminAPI(db_connection)

        jobs = await api.list_jobs(
            queue=unique_queue, tags={"customer": "acme", "region": "eu"}
        )

        assert {j["id"] for j in jobs} == {self.acme}

    async def test_extra_tags_on_the_job_do_not_disqualify_it(
        self, db_connection, unique_queue
    ):
        """One pair finds a job carrying two."""
        api = AdminAPI(db_connection)

        jobs = await api.list_jobs(queue=unique_queue, tags={"region": "eu"})

        assert {j["id"] for j in jobs} == {self.acme, self.globex}

    async def test_an_unknown_tag_matches_nothing(self, db_connection, unique_queue):
        api = AdminAPI(db_connection)

        assert (
            await api.list_jobs(queue=unique_queue, tags={"customer": "initech"}) == []
        )

    async def test_no_tag_filter_still_returns_everything(
        self, db_connection, unique_queue
    ):
        """The untagged job is unaffected by the feature existing."""
        api = AdminAPI(db_connection)

        jobs = await api.list_jobs(queue=unique_queue)

        assert {j["id"] for j in jobs} == {
            self.acme,
            self.acme_us,
            self.globex,
            self.untagged,
        }

    async def test_tags_are_reported_on_every_job(self, db_connection, unique_queue):
        """Including the untagged one, which reports {} rather than null."""
        api = AdminAPI(db_connection)

        by_id = {j["id"]: j for j in await api.list_jobs(queue=unique_queue)}

        assert by_id[self.acme]["tags"] == {"customer": "acme", "region": "eu"}
        assert by_id[self.untagged]["tags"] == {}

    async def test_client_search_filters_by_tag(self, client, unique_queue):
        jobs = await client.search_jobs(tags={"customer": "acme"})

        assert {j.id for j in jobs} == {self.acme, self.acme_us}
        assert {j.id: j.tags["region"] for j in jobs} == {
            self.acme: "eu",
            self.acme_us: "us",
        }

    async def test_client_search_intersects(self, client, unique_queue):
        jobs = await client.search_jobs(tags={"customer": "acme", "region": "us"})

        assert [j.id for j in jobs] == [self.acme_us]

    async def test_non_ascii_tag_values_filter_exactly(self, client, unique_queue):
        job_id = await client.enqueue(OK, queue=unique_queue, tags={"city": NON_ASCII})

        jobs = await client.search_jobs(tags={"city": NON_ASCII})

        assert {j.id for j in jobs} == {job_id}


class TestATagIsItsType:
    """The kind is part of the tag: "1", 1, 1.0 and True are four tags."""

    @pytest.fixture(autouse=True)
    async def jobs(self, client, unique_queue):
        self.by_value: dict[str, int] = {}
        for name, value in (
            ("text", "1"),
            ("integer", 1),
            ("float", 1.0),
            ("boolean", True),
            ("null", None),
        ):
            self.by_value[name] = await client.enqueue(
                OK, queue=unique_queue, tags={"k": value}
            )
        self.without = await client.enqueue(OK, queue=unique_queue, tags={"other": 1})

    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("text", "1"),
            ("integer", 1),
            ("float", 1.0),
            ("boolean", True),
            ("null", None),
        ],
    )
    async def test_each_value_finds_only_its_own_kind(
        self, client, unique_queue, name, value
    ):
        jobs = await client.search_jobs(tags={"k": value})

        assert [j.id for j in jobs] == [self.by_value[name]]

    async def test_a_null_tag_is_not_a_missing_one(self, db_connection, unique_queue):
        """{k: None} finds the job tagged k=None, not jobs without k."""
        jobs = await AdminAPI(db_connection).list_jobs(
            queue=unique_queue, tags={"k": None}
        )

        assert [j["id"] for j in jobs] == [self.by_value["null"]]


async def _seed_tagged_history(pool: Database) -> tuple[int, ...]:
    """A large untagged history with a small tagged slice inside it.

    That asymmetry is the point: tags are rare, which is what makes a
    sequential scan the wrong plan. Every job carries some tag of another
    key, so the lookup index is populated across the table rather than
    only where the answer is. Built on empty tables by ``seed_once``, so
    the measurement does not depend on what ran before it.
    """
    await pool.execute(
        """
        INSERT INTO jorb (job_name, kwargs, queue, state, created_at, updated_at,
                          run_at)
        SELECT 'tags.Job', '{}', 'plan_tags', 'finished'::text,
               now() - (i % 60) * interval '1 day',
               now() - (i % 60) * interval '1 day',
               now() - (i % 60) * interval '1 day'
        FROM generate_series(1, $1) i
        """,
        ROWS,
    )
    await pool.execute(
        """
        INSERT INTO jorb_tag (job_id, key, kind, text_value, int_value)
        SELECT id, 'shard', 'integer', NULL, id % 100 FROM jorb
        UNION ALL
        SELECT id, 'env', 'text', 'prod', NULL FROM jorb
        UNION ALL
        SELECT id, 'customer', 'text', 'acme', NULL FROM jorb WHERE id % $1 = 0
        UNION ALL
        SELECT id, 'region', 'text', 'eu', NULL FROM jorb WHERE id % $1 = 0
        UNION ALL
        SELECT id, 'batch', 'integer', NULL, 7 FROM jorb WHERE id % $1 = 0
        """,
        EVERY,
    )
    await settle(pool)
    return ()


@pytest.mark.owns_job_tables
class TestTagFilterPlan:
    """At 20,000 jobs the filter must probe the index, not read a table."""

    @pytest.fixture(autouse=True)
    async def seeded(self, db_pool):
        """The tagged history, built once and reused while the job tables
        still hold it (``seed_once``)."""
        await seed_once(db_pool, _seed_tagged_history)

    async def explain(self, pool: Database, tags: dict[str, TagValue]) -> str:
        clause, binds = tags_filter_sql(tags, 1)
        return await plan_for(pool, f"SELECT jorb.id FROM jorb WHERE {clause}", *binds)

    def assert_probes_the_index(self, plan: str) -> None:
        assert "jorb_tag_lookup_idx" in plan, plan
        assert_no_seq_scan(plan, "jorb")
        assert_no_seq_scan(plan, "jorb_tag")
        # Necessary alongside the index assertion: an index scan that reads
        # everything and discards it costs the same as a scan.
        assert rows_removed_by_filter(plan) == 0, plan

    async def test_a_text_tag_filter_uses_the_lookup_index(self, db_pool):
        plan = await self.explain(db_pool, {"customer": "acme"})

        self.assert_probes_the_index(plan)
        await assert_reads_far_less_than_a_scan(db_pool, plan, "jorb_tag")

    async def test_an_integer_tag_filter_is_one_index_range(self, db_pool):
        """The value columns before int_value are restated IS NULL, so the
        integer is an index condition, not a filter over every row of the key."""
        plan = await self.explain(db_pool, {"batch": 7})

        self.assert_probes_the_index(plan)
        assert "int_value = " in plan, plan
        await assert_reads_far_less_than_a_scan(db_pool, plan, "jorb_tag")

    async def test_several_tags_are_answered_by_the_index(self, db_pool):
        plan = await self.explain(
            db_pool, {"customer": "acme", "region": "eu", "batch": 7}
        )

        self.assert_probes_the_index(plan)
        # A range of the lookup index drives it and each further pair is an
        # index probe per candidate (the planner chooses which index), so
        # the whole answer costs less than one read of the tag table.
        assert buffers_in(plan) < await heap_pages(db_pool, "jorb_tag"), plan

    async def test_an_absent_tag_is_still_answered_by_the_index(self, db_pool):
        """The empty answer is the expensive one if it is not indexed."""
        plan = await self.explain(db_pool, {"customer": "initech"})

        self.assert_probes_the_index(plan)
        await assert_reads_far_less_than_a_scan(db_pool, plan, "jorb_tag")

    async def test_the_admin_api_query_itself_uses_the_index(self, db_pool):
        """Not a hand-written probe -- the SQL list_jobs actually builds."""
        clause, binds = tags_filter_sql({"customer": "acme"}, 2)
        plan = await plan_for(
            db_pool,
            f"{SELECT_JOBS_WITH_TAGS} WHERE queue = $1 AND {clause} "
            f"ORDER BY created_at DESC LIMIT 50",
            "plan_tags",
            *binds,
        )

        self.assert_probes_the_index(plan)

    async def test_the_filter_finds_exactly_the_slice(self, db_pool):
        api = AdminAPI(db_pool)

        jobs = await api.list_jobs(tags={"customer": "acme", "batch": 7}, limit=100)

        assert sorted(j["id"] for j in jobs) == list(range(EVERY, ROWS + 1, EVERY))
        assert all(j["tags"]["region"] == "eu" for j in jobs)


class TestTagCliFiltering:
    """`hyper jobs jobs list --tag key=value`, including how it fails."""

    @pytest.fixture
    def dsn(self, database_url: str) -> str:
        return database_url

    async def test_tag_filter_lists_only_the_tagged_job(
        self, client, dsn, unique_queue
    ):
        tagged = await client.enqueue(OK, queue=unique_queue, tags={"customer": "acme"})
        other = await client.enqueue(
            OK, queue=unique_queue, tags={"customer": "globex"}
        )

        result = await run_cli(
            "--database", dsn, "jobs", "list", "--tag", "customer=acme", "--json"
        )

        assert result.exit_code == 0, result.output
        assert [j["id"] for j in json.loads(result.output)] == [tagged]
        assert str(other) not in result.output

    async def test_a_json_value_matches_a_numeric_tag(self, client, dsn, unique_queue):
        """`--tag batch=7` has to find the number 7, not the string "7"."""
        job_id = await client.enqueue(OK, queue=unique_queue, tags={"batch": 7})
        await client.enqueue(OK, queue=unique_queue, tags={"batch": "7"})

        result = await run_cli(
            "--database", dsn, "jobs", "list", "--tag", "batch=7", "--json"
        )

        assert result.exit_code == 0, result.output
        assert [j["id"] for j in json.loads(result.output)] == [job_id]

    async def test_repeating_the_flag_intersects(self, client, dsn, unique_queue):
        both = await client.enqueue(
            OK, queue=unique_queue, tags={"customer": "acme", "region": "eu"}
        )
        await client.enqueue(
            OK, queue=unique_queue, tags={"customer": "acme", "region": "us"}
        )

        result = await run_cli(
            "--database",
            dsn,
            "jobs",
            "list",
            "--tag",
            "customer=acme",
            "--tag",
            "region=eu",
            "--json",
        )

        assert result.exit_code == 0, result.output
        assert [j["id"] for j in json.loads(result.output)] == [both]

    async def test_inspect_shows_the_tags(self, client, dsn, unique_queue):
        job_id = await client.enqueue(OK, queue=unique_queue, tags={"customer": "acme"})

        result = await run_cli("--database", dsn, "jobs", "inspect", str(job_id))

        assert result.exit_code == 0, result.output
        assert "acme" in result.output

    @pytest.mark.parametrize(
        "bad",
        ["customer", "=acme", 'k={"a": 1}', "k=[1, 2]"],
    )
    async def test_a_malformed_tag_fails_loudly(self, dsn, bad):
        """Never a silent widening to "all jobs" with exit 0.

        A mistyped filter that returns the whole table while reporting
        success is the failure this repo's non-zero-exit rule exists to
        prevent: a runbook chaining `hyper jobs ... && next-step` would take
        the wrong action on every job in the system.
        """
        result = await run_cli("--database", dsn, "jobs", "list", "--tag", bad)

        # 2, the status the command framework itself uses for bad arguments: this filter was
        # refused before anything was attempted
        assert result.exit_code == 2
        assert f"Error: Malformed --tag {bad!r}" in result.stderr

    @pytest.mark.parametrize(
        "bad",
        ["n=99999999999999999999", "k=" + "v" * (MAX_TAG_VALUE_LENGTH + 1)],
        ids=["above-int64", "long-value"],
    )
    async def test_a_tag_no_job_could_carry_fails_loudly(self, dsn, bad):
        """The enqueue's own refusal, applied to the filter: exit 2."""
        result = await run_cli("--database", dsn, "jobs", "list", "--tag", bad)

        assert result.exit_code == 2
        assert "Error: Malformed --tag:" in result.stderr

    async def test_a_malformed_tag_never_reaches_the_database(self):
        """Parsed before connecting: the message must not depend on the db."""
        result = await run_cli(
            "--database",
            "postgresql://nobody:nobody@127.0.0.1:1/nothing",
            "jobs",
            "list",
            "--tag",
            "customer",
        )

        assert result.exit_code == 2
        assert "Error: Malformed --tag 'customer': expected key=value" in result.stderr
        assert "Failed to connect to database" not in result.stderr
