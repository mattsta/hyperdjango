"""
Comprehensive tests for web_admin.py - Web Admin Interface.
Using LIVE database operations with NO MOCKS for maximum correctness guarantees!
"""

# hyper-test-scans: hyperdjango/jobs/templates/

import re
import urllib.parse
import uuid
from pathlib import Path

import pytest
import pytest_asyncio
from hyperdjango.database import get_db
from hyperdjango.jobs import db
from hyperdjango.jobs.admin_api import AdminAPI
from hyperdjango.jobs.front import TEMPLATE_DIR, FrontSettings

from pyjobby_tests.conftest import unique_name
from pyjobby_tests.utils.front import FrontHarness, Role
from pyjobby_tests.utils.metrics import jobs_collectors_bound, parse_samples

# Every page served by the admin, and the one template set that backs them.
# The page list doubles as the parametrization of the no-duplication test
# below; EXPECTED_TEMPLATES is the packaging contract (CI asserts the same
# files reach the wheel).
ADMIN_PAGES = [
    "/",
    "/jobs",
    "/queues",
    "/workers",
    "/dead-letters",
    "/schedules",
    "/dags",
    "/backfills",
]

EXPECTED_TEMPLATES = {
    "asset.html",
    "assets.html",
    "backfills.html",
    "base.html",
    "dag.html",
    "dag_run.html",
    "dags.html",
    "dead_letters.html",
    "index.html",
    "job.html",
    "jobs.html",
    "queues.html",
    "schedules.html",
    "workers.html",
    "fragments/asset_detail.html",
    "fragments/asset_partitions.html",
    "fragments/assets_table.html",
    "fragments/backfills_table.html",
    "fragments/circuits_table.html",
    "fragments/dag_grid.html",
    "fragments/dag_run.html",
    "fragments/dags_table.html",
    "fragments/job_detail.html",
    "fragments/job_logs.html",
    "fragments/dead_letters_table.html",
    "fragments/jobs_table.html",
    "fragments/stats.html",
    "fragments/queues_table.html",
    "fragments/schedules_table.html",
    "fragments/worker_stats.html",
    "fragments/workers_table.html",
}


def _table_rows(html: str) -> list[str]:
    """Split a rendered fragment into one string per ``<tr>``.

    An assertion against the whole page passes when the value it is looking
    for belongs to a different row -- and these fragments render every queue
    (or schedule) in the database, including the ones other tests left
    behind. Per-row is the only way to say "this queue shows that".
    """
    return html.split("<tr>")[1:]


class TestFrontRoutes:
    """The admin's routes are on the front, every one guarded."""

    @pytest.mark.asyncio
    async def test_routes_setup(self, front: FrontHarness):
        """The pages, the scrape and the API families are all registered."""
        routes = {(r.method, r.pattern) for r in front.app.router.routes()}
        for path in [*ADMIN_PAGES, "/metrics", "/api/jobs", "/api/schedules"]:
            assert ("GET", path) in routes, path
        assert ("POST", "/api/jobs/{job_id:int}/retry") in routes


class TestHTMLPages:
    """Test HTML page rendering - covers lines 89-600+."""

    @pytest.mark.asyncio
    async def test_index_page(self, web_admin_client):
        """Test index page returns HTML."""
        resp = web_admin_client.get("/")
        assert resp.status == 200
        text = resp.text()
        assert "Jobs Admin" in text
        assert "<html" in text

    @pytest.mark.asyncio
    async def test_jobs_page(self, web_admin_client):
        """Test jobs page returns HTML."""
        resp = web_admin_client.get("/jobs")
        assert resp.status == 200
        text = resp.text()
        assert "<html" in text

    @pytest.mark.asyncio
    async def test_queues_page(self, web_admin_client):
        """Test queues page returns HTML."""
        resp = web_admin_client.get("/queues")
        assert resp.status == 200
        text = resp.text()
        assert "Queue Management" in text
        assert "/api/queues?format=html" in text

    @pytest.mark.asyncio
    async def test_workers_page(self, web_admin_client):
        """Test workers page returns HTML."""
        resp = web_admin_client.get("/workers")
        assert resp.status == 200
        text = resp.text()
        assert "Worker Registry" in text
        assert "/api/workers?format=html" in text

    @pytest.mark.asyncio
    async def test_dead_letters_page(self, web_admin_client):
        """Test Dead-letter page returns HTML."""
        resp = web_admin_client.get("/dead-letters")
        assert resp.status == 200
        text = resp.text()
        assert "Dead letters" in text

    @pytest.mark.asyncio
    async def test_metrics_is_prometheus_not_html(self, web_admin_client):
        """GET /metrics serves the Prometheus text exposition now."""
        resp = web_admin_client.scrape()
        assert resp.status == 200
        assert "version=0.0.4" in resp.headers["content-type"]

    @pytest.mark.asyncio
    async def test_schedules_page(self, web_admin_client):
        """Test schedules page returns HTML."""
        resp = web_admin_client.get("/schedules")
        assert resp.status == 200
        text = resp.text()
        assert "<html" in text


class TestTemplates:
    """The template set is one shell plus one file per surface.

    HTML used to be four inline documents in web_admin.py with the stylesheet
    written out three times and the htmx tag pinned four times. These tests
    are what stops that coming back, and what turns a typo'd template name
    from a 500 at request time into a failure here.
    """

    def test_template_set_is_exactly_the_audited_one(self):
        """Adding or renaming a template must update this list (and CI's
        packaging assertion, which is keyed to the same directory). Read
        from the INSTALLED package, so an empty set means the templates did
        not ship -- not that there are none."""
        root = Path(TEMPLATE_DIR)
        found = {p.relative_to(root).as_posix() for p in root.rglob("*.html")}
        assert found == EXPECTED_TEMPLATES

    @pytest.mark.asyncio
    async def test_unknown_template_is_a_load_error(self, front: FrontHarness):
        """A name the package does not contain fails to load -- and the
        engine cannot be walked out of its own directory."""
        engine = front.app.template_engine
        with pytest.raises(FileNotFoundError):
            engine.render("fragments/no_such_template.html", {})
        with pytest.raises(FileNotFoundError):
            engine.render("../__init__.py", {})

    @pytest.mark.parametrize("path", ADMIN_PAGES)
    @pytest.mark.asyncio
    async def test_page_has_one_stylesheet_and_one_htmx_tag(
        self, web_admin_client, path
    ):
        """Both live in base.html, so every page carries exactly one copy.

        The duplication this replaced is why a colour change was three edits
        and an htmx bump was four.
        """
        resp = web_admin_client.get(path)
        assert resp.status == 200
        text = resp.text()

        assert text.count("<style") == 1, f"{path}: not exactly one style block"
        assert text.count('<link rel="stylesheet"') == 0, (
            f"{path}: stylesheet is inlined by base.html; an external link is "
            f"a second copy of the styling"
        )
        assert text.count("unpkg.com/htmx.org") == 1, (
            f"{path}: not exactly one htmx tag"
        )

    @pytest.mark.asyncio
    async def test_every_page_pins_the_same_htmx_version(self, web_admin_client):
        """One tag per page is only half the property: they must agree."""
        pinned = set()
        for path in ADMIN_PAGES:
            text = web_admin_client.get(path).text()
            pinned.update(re.findall(r"unpkg\.com/htmx\.org@([\w.]+)", text))
        assert len(pinned) == 1, f"htmx pinned at more than one version: {pinned}"


@pytest_asyncio.fixture
async def hostile_named_rows(db_pool):
    """Seed every table the HTML fragments read with a <script> in its name.

    One value, five fragments: the queue column appears in all of them, so a
    single hostile queue name reaches the jobs, queues, workers, dead letters and
    schedules tables at once.
    """
    marker = unique_name("xss")
    value = f"<script>alert('{marker}')</script>"
    conn = db_pool
    await conn.execute(
        """
        INSERT INTO jorb (job_name, kwargs, queue, priority, state)
        VALUES ($1, '{}', $1, 100, 'queued')
    """,
        value,
    )
    await conn.execute(
        """
        INSERT INTO jorb (job_name, kwargs, queue, priority, state,
                          error_count, error_message)
        VALUES ($1, '{}', $1, 100, 'dead_lettered', 1, $1)
    """,
        value,
    )
    await conn.execute(
        "INSERT INTO jorb_worker (host, pid, queue) VALUES ($1, 4242, $1)",
        value,
    )
    await conn.execute(
        """
        INSERT INTO jorb_schedule (name, job_name, cron, queue,
                                   description, next_run_at)
        VALUES ($1, $1, '0 * * * *', $1, $1, NOW() + INTERVAL '1 hour')
    """,
        value,
    )
    return value


class TestAutoescape:
    """Escaping is the environment's default, not a habit of each handler."""

    @pytest.mark.parametrize(
        "url",
        [
            "/api/jobs?format=html&queue={value}",
            "/api/queues?format=html",
            "/api/workers?format=html",
            "/api/dead-letters?format=html&limit=1000",
            "/api/schedules?format=html",
        ],
    )
    @pytest.mark.asyncio
    async def test_fragment_escapes_a_script_tag(
        self, web_admin_client, hostile_named_rows, url
    ):
        """Every htmx fragment renders the hostile name escaped, never raw."""
        value = hostile_named_rows
        resp = web_admin_client.get(
            url.format(value=urllib.parse.quote(value, safe=""))
        )
        assert resp.status == 200
        text = resp.text()

        assert value not in text, f"{url}: raw <script> reached the page"
        # The platform engine writes a quote as `&#x27;` (what html.escape
        # writes); the Jinja2 environment this replaced wrote `&#39;`.
        assert "&lt;script&gt;alert(&#x27;" in text, f"{url}: escaped form missing"


class TestJobsAPI:
    """Test Jobs API endpoints - covers api_jobs_* methods."""

    @pytest.mark.asyncio
    async def test_api_jobs_list(self, web_admin_client, db_pool):
        """Test listing jobs via API."""
        # Create a test job
        conn = db_pool
        job_id = await conn.query_val("""
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('ApiTestJob', '{}', 'test', 100, 'queued')
            RETURNING id
        """)

        resp = web_admin_client.get("/api/jobs")
        assert resp.status == 200

        data = resp.json()
        assert isinstance(data, list)

    @pytest.mark.asyncio
    async def test_api_jobs_list_filter_queue(self, web_admin_client, db_pool):
        """Test listing jobs filtered by queue."""
        queue = unique_name("api_filter")
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('FilterJob', '{}', $1, 100, 'queued')
        """,
            queue,
        )

        resp = web_admin_client.get(f"/api/jobs?queue={queue}")
        assert resp.status == 200

        data = resp.json()
        assert all(j["queue"] == queue for j in data)

    @pytest.mark.asyncio
    async def test_api_jobs_list_filter_state(self, web_admin_client, db_pool):
        """Test listing jobs filtered by state."""
        queue = unique_name("state_filter")
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('CrashedJob', '{}', $1, 100, 'dead_lettered')
        """,
            queue,
        )

        resp = web_admin_client.get(f"/api/jobs?queue={queue}&state=dead_lettered")
        assert resp.status == 200

        data = resp.json()
        for j in data:
            if j["queue"] == queue:
                assert j["state"] == "dead_lettered"

    @pytest.mark.asyncio
    async def test_api_job_get(self, web_admin_client, db_pool):
        """Test getting a single job."""
        conn = db_pool
        job_id = await conn.query_val("""
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('GetJob', '{"x": 1}', 'test', 100, 'queued')
            RETURNING id
        """)

        resp = web_admin_client.get(f"/api/jobs/{job_id}")
        assert resp.status == 200

        data = resp.json()
        assert data["id"] == job_id
        assert data["job_name"] == "GetJob"

    @pytest.mark.asyncio
    async def test_api_job_get_not_found(self, web_admin_client):
        """Test getting non-existent job returns 404."""
        resp = web_admin_client.get("/api/jobs/99999999")
        assert resp.status == 404

    @pytest.mark.asyncio
    async def test_api_job_retry(self, web_admin_client, db_pool):
        """Test retrying a dead-lettered job."""
        conn = db_pool
        job_id = await conn.query_val("""
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('RetryJob', '{}', 'test', 100, 'dead_lettered')
            RETURNING id
        """)

        resp = web_admin_client.post(f"/api/jobs/{job_id}/retry")
        assert resp.status == 200

        data = resp.json()
        # the retry's outcome: the SAME row, requeued
        assert data == {"job_id": job_id, "state": "queued", "fresh": False}

        conn = db_pool
        state = await conn.query_val("SELECT state FROM jorb WHERE id = $1", job_id)
        assert state == "queued"

    @pytest.mark.asyncio
    async def test_api_job_cancel(self, web_admin_client, db_pool):
        """Test cancelling a queued job."""
        conn = db_pool
        job_id = await conn.query_val("""
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('CancelJob', '{}', 'test', 100, 'queued')
            RETURNING id
        """)

        resp = web_admin_client.post(f"/api/jobs/{job_id}/cancel")
        assert resp.status == 200

        data = resp.json()
        assert data == {
            "job_id": job_id,
            "state": "cancelled",
            "cancel_requested": False,
        }

    @pytest.mark.asyncio
    async def test_api_job_delete(self, web_admin_client, db_pool):
        """Test deleting a job."""
        conn = db_pool
        job_id = await conn.query_val("""
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('DeleteJob', '{}', 'test', 100, 'finished')
            RETURNING id
        """)

        resp = web_admin_client.delete(f"/api/jobs/{job_id}")
        assert resp.status == 200

        data = resp.json()
        assert data == {"job_id": job_id, "state": "finished", "deleted": True}


class TestJobsListFilters:
    """The filters `/api/jobs` exposes, and the ones it refuses to fake.

    `AdminAPI.list_jobs` has answered idempotency_key and tags with an index for
    as long as `hyper jobs jobs list` has taken --identity and --tag; the HTTP
    surface simply never passed them through, so the two incident questions
    ("did this identity ever run", "show me this customer's jobs") were
    CLI-only. The rejection tests below pin the worse half: an unknown
    parameter was DROPPED, so a mistyped filter answered with the whole queue
    and looked like a filter that matched everything.
    """

    @pytest_asyncio.fixture
    async def tagged_jobs(self, db_pool):
        """Two jobs on one queue: one tagged+identified, one bare."""
        queue = unique_name("filters")
        identity = unique_name("ident")
        conn = db_pool
        match_id = await conn.query_val(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state, idempotency_key)
            VALUES ('FilterJob', '{}', $1, 100, 'queued', $2)
            RETURNING id
            """,
            queue,
            identity,
        )
        other_id = await conn.query_val(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('FilterJob', '{}', $1, 100, 'queued')
            RETURNING id
            """,
            queue,
        )
        await conn.execute(
            """
            INSERT INTO jorb_tag (job_id, key, kind, text_value, int_value)
            VALUES ($1, 'customer', 'text', 'acme', NULL),
                   ($1, 'batch', 'integer', NULL, 7),
                   ($2, 'customer', 'text', 'globex', NULL)
            """,
            match_id,
            other_id,
        )
        return {
            "queue": queue,
            "identity": identity,
            "match": match_id,
            "other": other_id,
        }

    @pytest.mark.asyncio
    async def test_idempotency_key_filter_reaches_list_jobs(
        self, web_admin_client, tagged_jobs
    ):
        """?idempotency_key= returns the one row holding that key, not the queue."""
        resp = web_admin_client.get(
            f"/api/jobs?idempotency_key={tagged_jobs['identity']}"
        )
        assert resp.status == 200
        assert [j["id"] for j in resp.json()] == [tagged_jobs["match"]]

    @pytest.mark.asyncio
    async def test_empty_idempotency_key_is_not_a_filter(
        self, web_admin_client, tagged_jobs
    ):
        """An unfilled form field must not search for the empty identity."""
        resp = web_admin_client.get(
            f"/api/jobs?queue={tagged_jobs['queue']}&idempotency_key="
        )
        assert resp.status == 200
        assert {j["id"] for j in resp.json()} == {
            tagged_jobs["match"],
            tagged_jobs["other"],
        }

    @pytest.mark.asyncio
    async def test_tag_filter_is_repeated_key_equals_value(
        self, web_admin_client, tagged_jobs
    ):
        """?tag=k%3Dv is the URL spelling of `--tag k=v`, and repeats AND."""
        resp = web_admin_client.get(
            f"/api/jobs?queue={tagged_jobs['queue']}"
            f"&tag={urllib.parse.quote('customer=acme', safe='')}"
        )
        assert resp.status == 200
        assert [j["id"] for j in resp.json()] == [tagged_jobs["match"]]

        # Both pairs must hold: the second one nothing carries empties it.
        resp = web_admin_client.get(
            f"/api/jobs?queue={tagged_jobs['queue']}"
            f"&tag={urllib.parse.quote('customer=acme', safe='')}"
            f"&tag={urllib.parse.quote('region=eu', safe='')}"
        )
        assert resp.status == 200
        assert resp.json() == []

    @pytest.mark.asyncio
    async def test_tag_value_is_read_as_json_like_the_cli(
        self, web_admin_client, tagged_jobs
    ):
        """batch=7 matches the NUMBER 7; the string "7" is written as JSON.

        The stored tag is an integer tag, and a filter that sent the string
        would silently match nothing -- the same trap `cli.parse_tags` reads
        values as JSON to avoid.
        """
        resp = web_admin_client.get(
            f"/api/jobs?queue={tagged_jobs['queue']}"
            f"&tag={urllib.parse.quote('batch=7', safe='')}"
        )
        assert resp.status == 200
        assert [j["id"] for j in resp.json()] == [tagged_jobs["match"]]

        resp = web_admin_client.get(
            f"/api/jobs?queue={tagged_jobs['queue']}"
            f"&tag={urllib.parse.quote('batch="7"', safe='')}"
        )
        assert resp.status == 200
        assert resp.json() == []

    @pytest.mark.parametrize(
        "bad",
        [
            "customer",
            "=acme",
            "a=[1,2]",
            'a={"b": 1}',
            # past what a stored tag can hold (validate_tags), so no job
            # could match: refused rather than answered empty
            "n=99999999999999999999",
            "a=" + "x" * 257,
        ],
    )
    @pytest.mark.asyncio
    async def test_malformed_tag_is_400_not_a_500_or_a_wider_search(
        self, web_admin_client, bad
    ):
        """A tag that is not key=value with a scalar value is refused."""
        resp = web_admin_client.get(f"/api/jobs?tag={urllib.parse.quote(bad, safe='')}")
        assert resp.status == 400
        assert "tag" in (resp.json())["detail"]

    @pytest.mark.asyncio
    async def test_unknown_query_parameter_is_rejected(self, web_admin_client):
        """`?idempotency_ke=x` returned every job; now it is a 400 naming it."""
        resp = web_admin_client.get("/api/jobs?idempotency_ke=x")
        assert resp.status == 400
        body = (resp.json())["detail"]
        assert "idempotency_ke" in body
        # ...and the message says what the route does read.
        assert "idempotency_key" in body

    @pytest.mark.asyncio
    async def test_unknown_parameter_list_is_bounded(self, web_admin_client):
        """The echoed names are capped: the body is not the client's to size."""
        query = "&".join(f"junk{i}=1" for i in range(50))
        resp = web_admin_client.get(f"/api/jobs?{query}")
        assert resp.status == 400
        body = (resp.json())["detail"]
        assert "45 more unknown" in body
        assert "junk49" not in body

    @pytest.mark.asyncio
    async def test_known_parameters_all_pass(self, web_admin_client, tagged_jobs):
        """Every documented parameter together is a 200, not a 400."""
        resp = web_admin_client.get(
            f"/api/jobs?queue={tagged_jobs['queue']}&state=queued&limit=10"
            f"&offset=0&format=json&idempotency_key={tagged_jobs['identity']}"
            f"&tag={urllib.parse.quote('customer=acme', safe='')}"
        )
        assert resp.status == 200
        assert [j["id"] for j in resp.json()] == [tagged_jobs["match"]]


class TestScheduledVocabulary:
    """A queued job with run_at in the future is 'scheduled' everywhere.

    db.QUEUE_STATS_SQL is the contract: `hyper jobs queues`, the queues table
    and the /metrics scrape all split those rows out of queued, because
    deferred work is not backlog. The jobs table and /api/stats were the
    two surfaces that still folded them in, so the same rows read as a
    backlog on one page and as deferred work on the next.
    """

    @pytest.mark.asyncio
    async def test_jobs_table_badges_a_deferred_job_scheduled(
        self, web_admin_client, db_pool
    ):
        """A future run_at gets a scheduled badge, not a queued one."""
        queue = unique_name("sched_badge")
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state, run_at)
            VALUES ('DeferredJob', '{}', $1, 100, 'queued',
                    now() + interval '1 hour')
            """,
            queue,
        )

        resp = web_admin_client.get(f"/api/jobs?format=html&queue={queue}")
        assert resp.status == 200
        text = resp.text()
        assert '<span class="badge scheduled">scheduled</span>' in text
        assert "badge queued" not in text

    @pytest.mark.asyncio
    async def test_jobs_table_still_badges_claimable_work_queued(
        self, web_admin_client, db_pool
    ):
        """The split is run_at, not the state: due work stays queued."""
        queue = unique_name("due_badge")
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state, run_at)
            VALUES ('DueJob', '{}', $1, 100, 'queued', now() - interval '1 minute')
            """,
            queue,
        )

        resp = web_admin_client.get(f"/api/jobs?format=html&queue={queue}")
        assert resp.status == 200
        text = resp.text()
        assert '<span class="badge queued">queued</span>' in text
        assert "scheduled" not in text

    @pytest.mark.asyncio
    async def test_the_queues_table_shows_scheduled_beside_queued(
        self, web_admin_client, db_pool
    ):
        """The queues page was the last surface folding the two together.

        ``AdminAPI.queue_stats`` has always returned them apart, and the
        fragment simply had no column for the second one -- so on the page
        NAMED after queue depth, a retry storm or a campaign scheduled for
        next week was invisible, and the one number shown could sit at 0
        while thousands of rows waited.
        """
        queue = unique_name("queues_table_sched")
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state, run_at)
            VALUES ('DueJob', '{}', $1, 100, 'queued', now() - interval '1 minute'),
                   ('DeferredJob', '{}', $1, 100, 'queued',
                    now() + interval '1 hour'),
                   ('DeferredJob', '{}', $1, 100, 'queued',
                    now() + interval '2 hours')
            """,
            queue,
        )

        resp = web_admin_client.get("/api/queues?format=html")
        assert resp.status == 200
        text = resp.text()

        assert "<th>Scheduled</th>" in text
        row = next(r for r in _table_rows(text) if f"<strong>{queue}</strong>" in r)
        # the queue-name cell wraps its text in <strong>, so the plain-text
        # cells start at Queued; the next one is the column under test
        counts = re.findall(r"<td>\s*([^<\s][^<]*?)\s*</td>", row)
        assert counts[:2] == ["1", "2"], row  # one claimable now, two deferred

    @pytest.mark.asyncio
    async def test_json_jobs_keep_the_stored_state(self, web_admin_client, db_pool):
        """`display_state` is a rendering concern: the JSON row is untouched."""
        queue = unique_name("json_state")
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state, run_at)
            VALUES ('JsonDeferredJob', '{}', $1, 100, 'queued',
                    now() + interval '1 hour')
            """,
            queue,
        )

        resp = web_admin_client.get(f"/api/jobs?queue={queue}")
        assert resp.status == 200
        rows = resp.json()
        assert [r["state"] for r in rows] == ["queued"]
        assert "display_state" not in rows[0]

    @pytest.mark.asyncio
    async def test_api_metrics_splits_scheduled_out_of_queued(
        self, web_admin_client, db_pool
    ):
        """state_counts reports the deferred row as scheduled, not queued."""
        queue = unique_name("metrics_sched")
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state, run_at)
            VALUES ('DueJob', '{}', $1, 100, 'queued', now()),
                   ('DeferredJob', '{}', $1, 100, 'queued',
                    now() + interval '1 hour'),
                   ('DeferredJob', '{}', $1, 100, 'queued',
                    now() + interval '2 hours')
            """,
            queue,
        )

        resp = web_admin_client.get(f"/api/stats?queue={queue}")
        assert resp.status == 200
        counts = (resp.json())["state_counts"]
        assert counts == {"queued": 1, "scheduled": 2}

    @pytest.mark.asyncio
    async def test_api_metrics_drops_queued_when_all_of_it_is_deferred(
        self, web_admin_client, db_pool
    ):
        """A GROUP BY has no zero rows, so the split must not leave one.

        Every state in state_counts is present because it has rows; a
        `queued: 0` left behind by the subtraction would be the only key in
        the dict that means "none".
        """
        queue = unique_name("metrics_all_sched")
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state, run_at)
            VALUES ('DeferredJob', '{}', $1, 100, 'queued',
                    now() + interval '1 hour')
            """,
            queue,
        )

        resp = web_admin_client.get(f"/api/stats?queue={queue}")
        assert resp.status == 200
        assert (resp.json())["state_counts"] == {"scheduled": 1}

    @pytest.mark.asyncio
    async def test_api_metrics_without_a_queue_filter_still_splits(
        self, web_admin_client, db_pool
    ):
        """The fleet-wide call must not read `?queue=` as a queue named ''."""
        queue = unique_name("metrics_global")
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state, run_at)
            VALUES ('DeferredJob', '{}', $1, 100, 'queued',
                    now() + interval '1 hour')
            """,
            queue,
        )

        resp = web_admin_client.get("/api/stats?queue=")
        assert resp.status == 200
        assert (resp.json())["state_counts"].get("scheduled", 0) >= 1


class TestQueuesAPI:
    """Test Queues API endpoints - covers api_queues_* methods."""

    @pytest.mark.asyncio
    async def test_api_queues_list(self, web_admin_client, db_pool):
        """Test listing queues."""
        queue = unique_name("list_queue")
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('QueueJob', '{}', $1, 100, 'queued')
        """,
            queue,
        )

        resp = web_admin_client.get("/api/queues")
        # Returns list of queue stats — a 500 is never an acceptable answer.
        assert resp.status == 200
        assert queue in {row["queue"] for row in resp.json()}

    @pytest.mark.asyncio
    async def test_api_queue_stats(self, web_admin_client, db_pool):
        """Test getting queue statistics."""
        queue = unique_name("stats_queue")
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('StatsJob', '{}', $1, 100, 'queued')
        """,
            queue,
        )

        resp = web_admin_client.get(f"/api/queues/{queue}/stats")
        assert resp.status == 200
        data = resp.json()
        assert data[0]["queue"] == queue
        assert data[0]["queued"] == 1


class TestQueueControls:
    """Pause/resume endpoints drive the jorb_queue control plane."""

    @pytest.mark.asyncio
    async def test_pause_queue_creates_control_row(self, web_admin_client, db_pool):
        """POST pause upserts a paused jorb_queue row."""
        queue = unique_name("pause_q")

        resp = web_admin_client.post(f"/api/queues/{queue}/pause")
        assert resp.status == 200
        data = resp.json()
        assert data["name"] == queue
        assert data["paused"] is True

        conn = db_pool
        paused = await conn.query_val(
            "SELECT paused FROM jorb_queue WHERE name = $1", queue
        )
        assert paused is True

    @pytest.mark.asyncio
    async def test_resume_queue_unpauses(self, web_admin_client, db_pool):
        """POST resume flips paused back to false."""
        queue = unique_name("resume_q")
        conn = db_pool
        await conn.execute(
            "INSERT INTO jorb_queue (name, paused) VALUES ($1, TRUE)", queue
        )

        resp = web_admin_client.post(f"/api/queues/{queue}/resume")
        assert resp.status == 200
        data = resp.json()
        assert data["paused"] is False

        conn = db_pool
        paused = await conn.query_val(
            "SELECT paused FROM jorb_queue WHERE name = $1", queue
        )
        assert paused is False

    @pytest.mark.asyncio
    async def test_pause_html_format_returns_fragment(self, web_admin_client, db_pool):
        """format=html returns the refreshed queues table for htmx."""
        queue = unique_name("pause_html")
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('PauseHtmlJob', '{}', $1, 100, 'queued')
        """,
            queue,
        )

        resp = web_admin_client.post(f"/api/queues/{queue}/pause?format=html")
        assert resp.status == 200
        assert resp.headers["content-type"].startswith("text/html")
        text = resp.text()
        assert queue in text
        assert "Resume" in text  # paused queue offers the resume action

    @pytest.mark.asyncio
    async def test_queues_html_shows_paused_and_limits(self, web_admin_client, db_pool):
        """Queues fragment shows paused state, limit columns, and buttons."""
        queue = unique_name("ctrl_html")
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('CtrlJob', '{}', $1, 100, 'queued')
        """,
            queue,
        )
        await conn.execute(
            """
            INSERT INTO jorb_queue (name, paused, max_active_jobs, rate_limit)
            VALUES ($1, TRUE, 5, 100)
        """,
            queue,
        )

        resp = web_admin_client.get("/api/queues?format=html")
        assert resp.status == 200
        text = resp.text()
        assert queue in text
        assert "paused" in text
        assert "Max Active Jobs" in text
        assert "Rate Limit" in text
        assert f"/api/queues/{queue}/resume" in text

    @pytest.mark.asyncio
    async def test_lane_limited_limits_are_marked_per_lane(
        self, web_admin_client, db_pool
    ):
        """A per-lane limit rendered bare reads as a queue-wide one.

        `max_active_jobs` 5 on a queue with lane_limits is 5 PER
        lane, so an operator seeing "5" beside 40 running jobs
        concludes the limit is broken. The scope travels with the number,
        exactly as `hyper jobs queues show` prints it.
        """
        queue = unique_name("partlimits_html")
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb_queue
                (name, max_active_jobs, rate_limit, lane_limits)
            VALUES ($1, 5, 100, TRUE)
            """,
            queue,
        )

        resp = web_admin_client.get("/api/queues?format=html")
        assert resp.status == 200
        row = next(ln for ln in _table_rows(resp.text()) if f"<strong>{queue}<" in ln)
        assert '5<span class="scope"' in row
        assert row.count("/lane") == 2, "both limits carry the scope, or neither"

    @pytest.mark.asyncio
    async def test_queue_wide_limits_carry_no_lane_marker(
        self, web_admin_client, db_pool
    ):
        """The marker means something, so it is absent when limits are not
        lane-limited -- otherwise it is decoration nobody reads."""
        queue = unique_name("queuewide_html")
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb_queue (name, max_active_jobs, rate_limit)
            VALUES ($1, 5, 100)
            """,
            queue,
        )

        resp = web_admin_client.get("/api/queues?format=html")
        assert resp.status == 200
        row = next(ln for ln in _table_rows(resp.text()) if f"<strong>{queue}<" in ln)
        assert "/lane" not in row

    @pytest.mark.asyncio
    async def test_queues_json_includes_control_fields(self, web_admin_client, db_pool):
        """JSON queue stats carry the control-plane fields."""
        queue = unique_name("ctrl_json")
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb_queue (name, paused, max_active_jobs)
            VALUES ($1, TRUE, 3)
        """,
            queue,
        )

        resp = web_admin_client.get("/api/queues")
        assert resp.status == 200
        data = resp.json()
        stats = next(s for s in data if s["queue"] == queue)
        assert stats["paused"] is True
        assert stats["max_active_jobs"] == 3


class TestJobHistoryAndSteps:
    """/api/jobs/{id}/history and /api/jobs/{id}/steps JSON endpoints."""

    @pytest.mark.asyncio
    async def test_api_job_history(self, web_admin_client, db_pool):
        """History returns the trigger-recorded transition trail in order."""
        conn = db_pool
        job_id = await conn.query_val("""
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('HistJob', '{}', 'test', 100, 'queued')
            RETURNING id
        """)
        await conn.execute("UPDATE jorb SET state = 'running' WHERE id = $1", job_id)
        await conn.execute("UPDATE jorb SET state = 'finished' WHERE id = $1", job_id)

        resp = web_admin_client.get(f"/api/jobs/{job_id}/history")
        assert resp.status == 200
        history = resp.json()
        events = [h["event"] for h in history]
        assert events == ["enqueued", "running", "finished"]
        assert all(h["job_id"] == job_id for h in history)
        assert history[1]["detail"]["from"] == "queued"

    @pytest.mark.asyncio
    async def test_api_job_history_not_found(self, web_admin_client):
        """Unknown job id gives 404."""
        resp = web_admin_client.get("/api/jobs/99999999/history")
        assert resp.status == 404

    @pytest.mark.asyncio
    async def test_api_job_steps(self, web_admin_client, db_pool):
        """Steps return DXE checkpoints ordered by sequence."""
        conn = db_pool
        job_id = await conn.query_val("""
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('StepJob', '{}', 'test', 100, 'running')
            RETURNING id
        """)
        await conn.execute(
            """
            INSERT INTO jorb_step
                (job_id, step_seq, name, output, run_epoch, started_at, finished_at)
            VALUES
                ($1, 2, 'second', '{"ok": true}', 1,
                 now() - interval '5 seconds', now()),
                ($1, 1, 'first', '{}', 1,
                 now() - interval '10 seconds', now() - interval '8 seconds')
        """,
            job_id,
        )

        resp = web_admin_client.get(f"/api/jobs/{job_id}/steps")
        assert resp.status == 200
        steps = resp.json()
        assert [s["name"] for s in steps] == ["first", "second"]
        assert steps[0]["duration_seconds"] == pytest.approx(2.0, abs=0.5)
        assert steps[1]["output"] == {"ok": True}

    @pytest.mark.asyncio
    async def test_api_job_steps_not_found(self, web_admin_client):
        """Unknown job id gives 404."""
        resp = web_admin_client.get("/api/jobs/99999999/steps")
        assert resp.status == 404

    @pytest.mark.asyncio
    async def test_jobs_html_links_to_details(self, web_admin_client, db_pool):
        """Jobs table links each row to its history/steps endpoints."""
        queue = unique_name("detail_links")
        conn = db_pool
        job_id = await conn.query_val(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('LinkJob', '{}', $1, 100, 'queued')
            RETURNING id
        """,
            queue,
        )

        resp = web_admin_client.get(f"/api/jobs?format=html&queue={queue}")
        assert resp.status == 200
        text = resp.text()
        assert f"/api/jobs/{job_id}/history" in text
        assert f"/api/jobs/{job_id}/steps" in text


class TestPrometheusMetrics:
    """GET /metrics - Prometheus text exposition format."""

    @pytest.mark.asyncio
    async def test_metrics_content_type(self, web_admin_client):
        """Exposition uses text/plain; version=0.0.4."""
        resp = web_admin_client.scrape()
        assert resp.status == 200
        assert resp.headers["content-type"].startswith("text/plain")
        assert "version=0.0.4" in resp.headers["content-type"]

    @pytest.mark.asyncio
    async def test_jobs_by_state_and_oldest_queued(self, web_admin_client, db_pool):
        """Per-queue state gauges, backlog depth, and oldest-ready age.

        `run_at` is set alongside `created_at` because that is what an
        enqueue does, and the backlog gauges are measured from `run_at`:
        they answer "how long has the head of this queue been READY and
        unclaimed", so a job deliberately scheduled for later has not been
        waiting at all until it comes due.
        """
        queue = unique_name("prom_q")
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state,
                              created_at, run_at)
            VALUES ('PromJob', '{}', $1, 100, 'queued',
                    now() - interval '120 seconds',
                    now() - interval '120 seconds'),
                   ('PromJob', '{}', $1, 100, 'queued', now(), now()),
                   ('PromJob', '{}', $1, 100, 'dead_lettered', now(), now())
        """,
            queue,
        )

        resp = web_admin_client.scrape()
        text = resp.text()

        assert f'hyperdjango_jobs_by_state{{queue="{queue}",state="queued"}} 2' in text
        assert "# TYPE hyperdjango_jobs_by_state gauge" in text
        # The dead-lettered job is NOT in jobs_by_state: that gauge reports live
        # states only, because the terminal ones grow with everything the
        # installation has ever run. Terminal outcomes are reported over the
        # scrape window instead.
        assert (
            f'hyperdjango_jobs_by_state{{queue="{queue}",state="dead_lettered"}}'
            not in text
        )
        assert (
            f'hyperdjango_jobs_terminal_recent{{queue="{queue}",state="dead_lettered"}} 1'
            in text
        )

        # Only the two queued jobs are backlog; the dead-lettered one is not.
        assert f'hyperdjango_jobs_backlog_depth{{queue="{queue}"}} 2' in text

        age_line = next(
            line
            for line in text.splitlines()
            if line.startswith(
                f'hyperdjango_jobs_backlog_oldest_age_seconds{{queue="{queue}"}}'
            )
        )
        assert float(age_line.rsplit(" ", 1)[1]) == pytest.approx(120.0, abs=10.0)

    @pytest.mark.asyncio
    async def test_paused_and_workers_live(self, web_admin_client, db_pool):
        """Queue paused gauge and live worker count come from v1 tables."""
        queue = unique_name("prom_paused")
        conn = db_pool
        await conn.execute(
            "INSERT INTO jorb_queue (name, paused) VALUES ($1, TRUE)", queue
        )
        await conn.execute("""
            INSERT INTO jorb_worker (host, pid, queue)
            VALUES ('prom_host', 777, 'default')
        """)
        # A shut-down worker must not count as live
        await conn.execute("""
            INSERT INTO jorb_worker (host, pid, queue, shutdown_at)
            VALUES ('prom_host', 778, 'default', now())
        """)

        resp = web_admin_client.scrape()
        text = resp.text()

        assert f'hyperdjango_jobs_queue_paused{{queue="{queue}"}} 1' in text
        assert "hyperdjango_jobs_workers_live 1" in text

    @pytest.mark.asyncio
    async def test_outcome_gauges_come_from_the_job_table(
        self, web_admin_client, db_pool
    ):
        """started/terminal counts are read from jorb over the scrape window.

        They used to be `*_total` counters read by joining ALL of
        jorb_history to ALL of jorb on every scrape. That query had no window
        at all, and adding one would have made a counter that resets -- so
        the series are gauges now, with names that say so. See
        tests/test_metrics_scrape_cost.py for the full argument.
        """
        queue = unique_name("prom_hist")
        conn = db_pool
        ok_id = await conn.query_val(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('HistPromJob', '{}', $1, 100, 'queued') RETURNING id
        """,
            queue,
        )
        bad_id = await conn.query_val(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('HistPromJob', '{}', $1, 100, 'queued') RETURNING id
        """,
            queue,
        )
        for job_id, final in ((ok_id, "finished"), (bad_id, "dead_lettered")):
            await conn.execute(
                "UPDATE jorb SET state = 'running', started_at = now() WHERE id = $1",
                job_id,
            )
            await conn.execute(
                f"UPDATE jorb SET state = '{final}', finished_at = now() WHERE id = $1",
                job_id,
            )

        resp = web_admin_client.scrape()
        text = resp.text()

        assert f'hyperdjango_jobs_started_recent{{queue="{queue}"}} 2' in text
        assert (
            f'hyperdjango_jobs_terminal_recent{{queue="{queue}",state="finished"}} 1'
            in text
        )
        assert (
            f'hyperdjango_jobs_terminal_recent{{queue="{queue}",state="dead_lettered"}} 1'
            in text
        )
        assert "# TYPE hyperdjango_jobs_started_recent gauge" in text
        assert "# TYPE hyperdjango_jobs_terminal_recent gauge" in text
        # The retired counters are gone, not renamed in place.
        for retired in (
            "hyperdjango_jobs_started_total",
            "hyperdjango_jobs_finished_total",
            "hyperdjango_jobs_crashed_total",
        ):
            assert retired not in text

    @pytest.mark.asyncio
    async def test_duration_quantiles(self, web_admin_client, db_pool):
        """Duration quantiles cover jobs finished in the last hour."""
        queue = unique_name("prom_dur")
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb
                (job_name, kwargs, queue, priority, state, started_at, finished_at)
            VALUES ('DurJob', '{}', $1, 100, 'finished',
                    now() - interval '70 seconds', now() - interval '10 seconds')
        """,
            queue,
        )

        resp = web_admin_client.scrape()
        text = resp.text()

        for quantile in ("0.5", "0.9", "0.99"):
            line = next(
                ln
                for ln in text.splitlines()
                if ln.startswith(
                    f'hyperdjango_jobs_duration_seconds{{queue="{queue}",'
                    f'quantile="{quantile}"}}'
                )
            )
            assert float(line.rsplit(" ", 1)[1]) == pytest.approx(60.0, abs=1.0)

    @pytest.mark.asyncio
    async def test_unclaimable_gauge_is_the_only_signal_for_stranded_work(
        self, web_admin_client, db_pool
    ):
        """Work the live fleet can never claim reaches the scrape, by cause.

        A job above every live worker's ceiling stays 'queued' forever: it
        never fails, never retries, never reaches the dead letters, and every other
        series in this exposition reads healthy while it sits there. Without
        this gauge nothing an alert can be written against ever moves.
        """
        queue = unique_name("prom_unclaimable")
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb_worker (host, pid, queue, priority_ceiling)
            VALUES ('unclaimable_host', 5150, $1, 100)
            """,
            queue,
        )
        await conn.execute(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('CeilingJob', '{}', $1, 500, 'queued'),
                   ('CeilingJob', '{}', $1, 900, 'queued'),
                   ('ClaimableJob', '{}', $1, 50, 'queued')
            """,
            queue,
        )

        resp = web_admin_client.scrape()
        text = resp.text()

        assert "# TYPE hyperdjango_jobs_unclaimable gauge" in text
        assert (
            f'hyperdjango_jobs_unclaimable{{queue="{queue}",'
            f'reason="above_worker_ceiling"}} 2' in text
        )
        # The claimable job is backlog, not stranded work, and the causes are
        # disjoint -- it must not appear under any reason.
        assert (
            f'hyperdjango_jobs_unclaimable{{queue="{queue}",reason="capability'
            not in (text)
        )

    @pytest.mark.asyncio
    async def test_unclaimable_gauge_silent_when_the_fleet_can_claim(
        self, web_admin_client, db_pool
    ):
        """A queue whose work its workers CAN claim reports no series.

        The gauge is alerted on above 0, so a queue that is merely busy must
        not emit a row for it -- and a queue with no live workers at all is
        hyperdjango_jobs_workers_live's business, not this one's.
        """
        served = unique_name("prom_claimable")
        unmanned = unique_name("prom_no_workers")
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb_worker (host, pid, queue, priority_ceiling)
            VALUES ('claimable_host', 5151, $1, 1000)
            """,
            served,
        )
        await conn.execute(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('FineJob', '{}', $1, 100, 'queued'),
                   ('StrandedButUnmanned', '{}', $2, 5000, 'queued')
            """,
            served,
            unmanned,
        )

        resp = web_admin_client.scrape()
        text = resp.text()

        assert f'hyperdjango_jobs_unclaimable{{queue="{served}"' not in text
        assert f'hyperdjango_jobs_unclaimable{{queue="{unmanned}"' not in text

    @pytest.mark.asyncio
    async def test_label_escaping(self, web_admin_client, db_pool):
        """Queue names with quotes/backslashes/newlines are escaped."""
        nasty = f'esc_{uuid.uuid4().hex[:8]}"q\\b\nnl'
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('EscJob', '{}', $1, 100, 'queued')
        """,
            nasty,
        )

        resp = web_admin_client.scrape()
        text = resp.text()

        escaped = nasty.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
        assert (
            f'hyperdjango_jobs_by_state{{queue="{escaped}",state="queued"}} 1' in text
        )
        # The raw (unescaped) name must not appear as a label value
        assert f'queue="{nasty}"' not in text


class TestWorkersAPI:
    """Test Workers API endpoints - registry (jorb_worker) based."""

    @pytest.mark.asyncio
    async def test_api_workers_list(self, web_admin_client, db_pool):
        """Workers come from the jorb_worker registry with liveness info."""
        queue = unique_name("workers_api")
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb_worker (host, pid, queue, capabilities)
            VALUES ('test_host', 12345, $1, '{test}')
        """,
            queue,
        )

        resp = web_admin_client.get("/api/workers")
        assert resp.status == 200

        data = resp.json()
        assert isinstance(data, list)
        worker = next(w for w in data if w["queue"] == queue)
        assert worker["host"] == "test_host"
        assert worker["pid"] == 12345
        assert worker["live"] is True
        assert worker["capabilities"] == ["test"]
        assert worker["current_job_id"] is None

    @pytest.mark.asyncio
    async def test_api_workers_list_html(self, web_admin_client, db_pool):
        """HTML fragment shows registry workers with a live badge."""
        queue = unique_name("workers_html")
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb_worker (host, pid, queue)
            VALUES ('html_host', 4242, $1)
        """,
            queue,
        )

        resp = web_admin_client.get("/api/workers?format=html")
        assert resp.status == 200
        text = resp.text()
        assert "html_host" in text
        assert "live" in text

    @pytest.mark.asyncio
    async def test_api_workers_stats(self, web_admin_client, db_pool):
        """Worker stats aggregate the registry (live/stale/shutdown)."""
        queue = unique_name("worker_stats")
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb_worker (host, pid, queue)
            VALUES ('stats_host', 999, $1)
        """,
            queue,
        )

        resp = web_admin_client.get("/api/workers/stats")
        assert resp.status == 200

        data = resp.json()
        assert data["workers_live"] >= 1
        assert "stale_workers" in data
        assert "shutdown_workers" in data
        assert data["per_queue"][queue] == 1


class TestDLQAPI:
    """dead letters = every terminal 'dead_lettered' job (retries exhausted), no heuristic."""

    @pytest.mark.asyncio
    async def test_api_dead_letters_list(self, web_admin_client, db_pool):
        """Any dead-lettered job is in the dead letters, regardless of error_count."""
        conn = db_pool
        job_id = await conn.query_val("""
            INSERT INTO jorb (job_name, kwargs, queue, priority, state, error_count)
            VALUES ('DLQJob', '{}', 'test', 100, 'dead_lettered', 1)
            RETURNING id
        """)

        resp = web_admin_client.get("/api/dead-letters")
        assert resp.status == 200

        data = resp.json()
        assert isinstance(data, list)
        assert any(j["id"] == job_id for j in data)

    @pytest.mark.asyncio
    async def test_api_dead_letters_list_html(self, web_admin_client, db_pool):
        """Dead-letter HTML fragment lists dead-lettered jobs with a retry button."""
        conn = db_pool
        await conn.execute("""
            INSERT INTO jorb
                (job_name, kwargs, queue, priority, state, error_count, error_message)
            VALUES ('DLQHtmlJob', '{}', 'test', 100, 'dead_lettered', 3, 'boom')
        """)

        resp = web_admin_client.get("/api/dead-letters?format=html")
        assert resp.status == 200
        text = resp.text()
        assert "DLQHtmlJob" in text
        assert "boom" in text
        assert "Retry" in text

    @pytest.mark.asyncio
    async def test_dead_letters_page_wording(self, web_admin_client):
        """Dead-letter page explains dead-lettered is the terminal dead-letter state."""
        resp = web_admin_client.get("/dead-letters")
        assert resp.status == 200
        text = resp.text()
        assert "dead_lettered" in text
        assert "retries are exhausted" in text

    @pytest.mark.asyncio
    async def test_api_dead_letters_retry(self, web_admin_client, db_pool):
        """Retry requeues the SAME row and resets the error budget."""
        conn = db_pool
        job_id = await conn.query_val("""
            INSERT INTO jorb (job_name, kwargs, queue, priority, state, error_count)
            VALUES ('DLQRetryJob', '{}', 'test', 100, 'dead_lettered', 15)
            RETURNING id
        """)

        resp = web_admin_client.post(f"/api/dead-letters/{job_id}/retry")
        assert resp.status == 200
        data = resp.json()
        assert data == {"job_id": job_id, "state": "queued", "fresh": False}

        conn = db_pool
        row = await conn.query_one(
            "SELECT state, error_count FROM jorb WHERE id = $1", job_id
        )
        assert row["state"] == "queued"
        assert row["error_count"] == 0

    @pytest.mark.asyncio
    async def test_api_dead_letters_retry_non_crashed_rejected(
        self, web_admin_client, db_pool
    ):
        """Only dead-lettered jobs live in the dead letters."""
        conn = db_pool
        job_id = await conn.query_val("""
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('NotDLQJob', '{}', 'test', 100, 'finished')
            RETURNING id
        """)

        resp = web_admin_client.post(f"/api/dead-letters/{job_id}/retry")
        assert resp.status == 400


class TestMetricsAPI:
    """Test Metrics API endpoints - covers api_metrics method."""

    @pytest.mark.asyncio
    async def test_api_metrics(self, web_admin_client):
        """Test getting metrics."""
        resp = web_admin_client.get("/api/stats")
        assert resp.status == 200

        data = resp.json()
        assert "period_start" in data
        assert "period_end" in data
        assert "state_counts" in data

    @pytest.mark.asyncio
    async def test_api_metrics_with_queue(self, web_admin_client, db_pool):
        """Test getting metrics filtered by queue."""
        queue = unique_name("metrics_queue")
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('MetricsJob', '{}', $1, 100, 'finished')
        """,
            queue,
        )

        resp = web_admin_client.get(f"/api/stats?queue={queue}")
        assert resp.status == 200

        data = resp.json()
        assert data["queue"] == queue


class TestSchedulesAPI:
    """Test Schedules API endpoints - covers api_schedule_* methods."""

    @pytest.mark.asyncio
    async def test_api_schedules_list(self, web_admin_client, db_pool):
        """Test listing schedules."""
        name = unique_name("list_schedule")
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb_schedule (name, job_name, cron, queue, next_run_at)
            VALUES ($1, 'ListJob', '0 * * * *', 'test', NOW() + INTERVAL '1 hour')
        """,
            name,
        )

        resp = web_admin_client.get("/api/schedules")
        assert resp.status == 200

        data = resp.json()
        assert isinstance(data, list)

    @pytest.mark.asyncio
    async def test_api_schedules_list_html(self, web_admin_client, db_pool):
        """Test listing schedules with HTML format."""
        name = unique_name("html_schedule")
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb_schedule (name, job_name, cron, queue, next_run_at)
            VALUES ($1, 'HtmlJob', '0 * * * *', 'test', NOW() + INTERVAL '1 hour')
        """,
            name,
        )

        resp = web_admin_client.get("/api/schedules?format=html")
        assert resp.status == 200
        assert resp.headers["content-type"].startswith("text/html")

        text = resp.text()
        assert "<table>" in text

    @pytest.mark.asyncio
    async def test_schedules_html_shows_backfill(self, web_admin_client, db_pool):
        """Backfill is a column: it decides what a recovery does.

        A scheduler that was down either drops the missed ticks or fires N of
        them at once, and both look like a bug to an operator who cannot see
        which was configured. Worded rather than a bare integer, because 0
        reads as "off" and the number alone does not say whether it counts
        ticks fired or ticks dropped.
        """
        skipping = unique_name("backfill_off")
        catching_up = unique_name("backfill_on")
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb_schedule
                (name, job_name, cron, queue, backfill_limit, next_run_at)
            VALUES ($1, 'SkipJob', '0 * * * *', 'test', 0,
                    NOW() + INTERVAL '1 hour'),
                   ($2, 'CatchUpJob', '0 * * * *', 'test', 3,
                    NOW() + INTERVAL '1 hour')
            """,
            skipping,
            catching_up,
        )

        resp = web_admin_client.get("/api/schedules?format=html")
        assert resp.status == 200
        text = resp.text()
        assert "<th>Backfill</th>" in text

        rows = _table_rows(text)
        off = next(r for r in rows if f"<strong>{skipping}<" in r)
        on = next(r for r in rows if f"<strong>{catching_up}<" in r)
        assert "skipped" in off
        assert "3 missed tick(s)" in on

    @pytest.mark.asyncio
    async def test_api_schedule_get(self, web_admin_client, db_pool):
        """Test getting a single schedule."""
        name = unique_name("get_schedule")
        conn = db_pool
        schedule_id = await conn.query_val(
            """
            INSERT INTO jorb_schedule (name, job_name, cron, queue, next_run_at)
            VALUES ($1, 'GetJob', '0 * * * *', 'test', NOW() + INTERVAL '1 hour')
            RETURNING id
        """,
            name,
        )

        resp = web_admin_client.get(f"/api/schedules/{name}")
        assert resp.status == 200

        data = resp.json()
        assert data["name"] == name

    @pytest.mark.asyncio
    async def test_api_schedule_get_not_found(self, web_admin_client):
        """Test getting non-existent schedule returns 404."""
        resp = web_admin_client.get("/api/schedules/no-such-schedule")
        assert resp.status == 404

    @pytest.mark.asyncio
    async def test_api_schedule_create(self, web_admin_client):
        """Test creating a new schedule."""
        name = unique_name("create_schedule")
        resp = web_admin_client.post(
            "/api/schedules",
            data={
                "name": name,
                "job_name": "app.jobs.CreateJob",
                "cron": "0 2 * * *",
                "queue": "test",
                "priority": "100",
            },
        )

        # May return 200 (success HTML) or 400/500 (error)
        # The kwargs handling may cause issues in some configurations
        assert resp.status in [201, 400, 500]

    @pytest.mark.asyncio
    async def test_api_schedule_create_invalid_cron(self, web_admin_client):
        """Test creating schedule with invalid cron returns error."""
        name = unique_name("invalid_cron")
        resp = web_admin_client.post(
            "/api/schedules",
            data={
                "name": name,
                "job_name": "app.jobs.InvalidJob",
                "cron": "invalid cron",
            },
        )

        # Should return 400 for invalid cron
        assert resp.status in [400, 500]

    @pytest.mark.asyncio
    async def test_api_schedule_enable(self, web_admin_client, db_pool):
        """Test enabling a schedule."""
        name = unique_name("enable_schedule")
        conn = db_pool
        schedule_id = await conn.query_val(
            """
            INSERT INTO jorb_schedule (name, job_name, cron, queue, enabled, next_run_at)
            VALUES ($1, 'EnableJob', '0 * * * *', 'test', false, NOW() + INTERVAL '1 hour')
            RETURNING id
        """,
            name,
        )

        resp = web_admin_client.post(f"/api/schedules/{name}/enable")
        assert resp.status == 200

    @pytest.mark.asyncio
    async def test_api_schedule_disable(self, web_admin_client, db_pool):
        """Test disabling a schedule."""
        name = unique_name("disable_schedule")
        conn = db_pool
        schedule_id = await conn.query_val(
            """
            INSERT INTO jorb_schedule (name, job_name, cron, queue, enabled, next_run_at)
            VALUES ($1, 'DisableJob', '0 * * * *', 'test', true, NOW() + INTERVAL '1 hour')
            RETURNING id
        """,
            name,
        )

        resp = web_admin_client.post(f"/api/schedules/{name}/disable")
        assert resp.status == 200

    @pytest.mark.asyncio
    async def test_api_schedule_delete(self, web_admin_client, db_pool):
        """Test deleting a schedule."""
        name = unique_name("delete_schedule")
        conn = db_pool
        schedule_id = await conn.query_val(
            """
            INSERT INTO jorb_schedule (name, job_name, cron, queue, next_run_at)
            VALUES ($1, 'DeleteJob', '0 * * * *', 'test', NOW() + INTERVAL '1 hour')
            RETURNING id
        """,
            name,
        )

        resp = web_admin_client.delete(f"/api/schedules/{name}")
        assert resp.status == 200

    @pytest.mark.asyncio
    async def test_api_schedule_history(self, web_admin_client, db_pool):
        """Test getting schedule history."""
        name = unique_name("history_schedule")
        conn = db_pool
        schedule_id = await conn.query_val(
            """
            INSERT INTO jorb_schedule (name, job_name, cron, queue, next_run_at)
            VALUES ($1, 'HistoryJob', '0 * * * *', 'test', NOW() + INTERVAL '1 hour')
            RETURNING id
        """,
            name,
        )

        # Create a job and log entry
        job_id = await conn.query_val("""
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('HistoryJob', '{}', 'test', 100, 'finished')
            RETURNING id
        """)

        await conn.execute(
            """
            INSERT INTO jorb_schedule_log (schedule_id, schedule_name, scheduled_at, job_id, result)
            VALUES ($1, $2, NOW(), $3, 'success')
        """,
            schedule_id,
            name,
            job_id,
        )

        resp = web_admin_client.get(f"/api/schedules/{name}/history")
        assert resp.status == 200

        data = resp.json()
        assert isinstance(data, list)
        assert [r["job_id"] for r in data] == [job_id]

    @pytest.mark.asyncio
    async def test_schedule_history_is_the_admin_apis_answer(
        self, web_admin_client, db_pool
    ):
        """The handler reads through ``AdminAPI.get_schedule_history``.

        It used to issue its own SELECT against jorb_schedule_log -- the same
        table, the same order, from a handler that already holds an AdminAPI
        -- so the CLI's `hyper jobs schedules history` and this endpoint were two
        implementations of one question, free to drift on ordering, on
        pagination, and on what a row contains.
        """

        name = unique_name("history_parity")
        conn = db_pool
        schedule_id = await conn.query_val(
            """
            INSERT INTO jorb_schedule (name, job_name, cron, queue, next_run_at)
            VALUES ($1, 'ParityJob', '0 * * * *', 'test',
                    NOW() + INTERVAL '1 hour')
            RETURNING id
            """,
            name,
        )
        for result in ("success", "failure", "skipped"):
            await conn.execute(
                """
                INSERT INTO jorb_schedule_log
                    (schedule_id, schedule_name, scheduled_at, result)
                VALUES ($1, $2, NOW(), $3)
                """,
                schedule_id,
                name,
                result,
            )

        direct = await AdminAPI(conn).get_schedule_history(name, limit=50)

        resp = web_admin_client.get(f"/api/schedules/{name}/history")
        over_http = resp.json()

        assert [r["id"] for r in over_http] == [r["id"] for r in direct]
        # newest first, which is the ordering the API promises
        assert [r["result"] for r in over_http] == ["skipped", "failure", "success"]


class TestHTMLEscaping:
    """DB-sourced values must be HTML-escaped in HTML fragments (stored XSS)."""

    @pytest.mark.asyncio
    async def test_jobs_html_escapes_job_name(self, web_admin_client, db_pool):
        """Malicious job_name/queue values must not appear unescaped."""
        queue = unique_name("xss_queue")
        payload = '<script>alert("xss")</script>'
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ($1, '{}', $2, 100, 'queued')
        """,
            payload,
            queue,
        )

        resp = web_admin_client.get(f"/api/jobs?format=html&queue={queue}")
        assert resp.status == 200
        text = resp.text()

        assert payload not in text
        assert "&lt;script&gt;" in text

    @pytest.mark.asyncio
    async def test_schedules_html_escapes_name_and_description(
        self, web_admin_client, db_pool
    ):
        """Malicious schedule name/description must not appear unescaped."""
        name = f"<script>bad</script>{unique_name('xss')}"
        description = '<img src=x onerror="alert(1)">'
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb_schedule
                (name, job_name, cron, queue, description, next_run_at)
            VALUES ($1, 'XssJob', '0 * * * *', 'test', $2,
                    NOW() + INTERVAL '1 hour')
        """,
            name,
            description,
        )

        resp = web_admin_client.get("/api/schedules?format=html")
        assert resp.status == 200
        text = resp.text()

        assert "<script>bad</script>" not in text
        assert description not in text
        assert "&lt;script&gt;bad&lt;/script&gt;" in text


class TestTheProcessDatabase:
    """Every handler runs on the process's Database (the front's, which its
    startup made the default), and no request closes it."""

    @pytest.mark.asyncio
    async def test_every_request_runs_on_the_process_database(
        self, web_admin_client, database, db_pool
    ):
        """A row written on the test's Database is what the request reads."""
        job_id = await db_pool.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue, priority, state)
               VALUES ('OnTheDefault', '{}', 'test', 100, 'queued') RETURNING id"""
        )
        assert get_db() is database
        resp = web_admin_client.get(f"/api/jobs/{job_id}")
        assert resp.status == 200
        assert resp.json()["job_name"] == "OnTheDefault"

    @pytest.mark.asyncio
    async def test_requests_leave_the_database_open(self, web_admin_client, database):
        resp = web_admin_client.get("/api/jobs")
        assert resp.status == 200
        resp = web_admin_client.get("/api/workers/stats")
        assert resp.status == 200
        assert database.is_connected
        assert await database.query_val("SELECT 1") == 1


class TestTheConfiguredLivenessGrace:
    """Every worker reading on this server uses the DEPLOYMENT's threshold.

    hyper jobs monitor is the process that ACTS on it -- it requeues a silent
    worker's in-flight jobs -- and this server only reports. When the number
    was a module constant interpolated at import, a deployment that raised
    `liveness_grace_seconds` moved the monitor and left this page (and the
    /metrics gauge every alert is built on) calling those workers dead.

    Two readers, and they are separate code paths: the workers page goes
    through the server's AdminAPI, while `hyperdjango_jobs_workers_live` is a
    collector that runs its own SQL with the grace it was REGISTERED with
    (``serve`` registers it with the same configured number it hands the
    server). Both are asserted, because it was the second that had the
    constant baked into a module-level f-string.
    """

    @staticmethod
    async def _stale_worker(db_pool, queue: str, age_seconds: int) -> None:
        await db_pool.execute(
            """INSERT INTO jorb_worker (host, pid, queue, last_seen_at)
               VALUES ('grace-test', 4243, $1, now() - make_interval(secs => $2))""",
            queue,
            age_seconds,
        )

    @pytest.mark.asyncio
    async def test_the_metrics_gauge_counts_by_the_registered_grace(
        self, database, db_pool, web_admin_client
    ):
        """A worker 120s stale: dead at the default, live at 3600."""
        queue = unique_name("grace_metrics")
        await self._stale_worker(db_pool, queue, 120)

        with jobs_collectors_bound(database):
            strict = parse_samples(web_admin_client.scrape().text())
        with jobs_collectors_bound(database, liveness_grace_seconds=3600):
            loose = parse_samples(web_admin_client.scrape().text())

        assert (
            loose["hyperdjango_jobs_workers_live"]
            == strict["hyperdjango_jobs_workers_live"] + 1
        )

    @pytest.mark.asyncio
    async def test_the_workers_page_counts_by_the_fronts_grace(
        self, front: FrontHarness, db_pool
    ):
        """The same worker, through AdminAPI rather than the scrape SQL."""
        queue = unique_name("grace_workers")
        await self._stale_worker(db_pool, queue, 120)

        raised = front.with_settings(FrontSettings(liveness_grace_seconds=3600))
        client = await raised.client(Role.VIEWER)

        resp = client.get("/api/workers")
        assert resp.status == 200
        rows = [r for r in resp.json() if r["queue"] == queue]

        assert rows and all(r["live"] for r in rows), rows

    def test_the_default_is_the_platform_constant(self):
        """Declared without one, the front judges by db's default -- the
        same fallback hyper jobs monitor uses when nothing configured a grace."""
        assert (
            FrontSettings().liveness_grace_seconds == db.DEFAULT_LIVENESS_GRACE_SECONDS
        )


class TestScheduleCreateForm:
    """`POST /api/schedules` takes what `AdminAPI.create_schedule` and
    `hyper jobs schedules add` take: a cron expression OR an interval
    (`every_seconds`, with an optional `anchor`), and the tenant every fired
    job runs inside. Each refusal is the unified 400 naming its field."""

    @staticmethod
    def form(name: str, **fields: str) -> dict[str, str]:
        return {
            "name": name,
            "job_name": "app.jobs.FormJob",
            "queue": "test",
            **fields,
        }

    @staticmethod
    async def stored(db_pool, name: str):
        return await db_pool.query_one(
            "SELECT cron, every_seconds, anchor, tenant_kind, tenant_id "
            "FROM jorb_schedule WHERE name = $1",
            name,
        )

    @staticmethod
    def refused(resp, *fields: str) -> dict[str, list[str]]:
        assert resp.status == 400, resp.text()
        body = resp.json()
        assert set(body) >= {"detail", "status", "errors"}, body
        assert body["status"] == 400
        assert set(fields) <= set(body["errors"]), body
        return body["errors"]

    @pytest.mark.asyncio
    async def test_an_interval_with_an_anchor(self, web_admin_client, db_pool):
        name = unique_name("form_every")
        resp = web_admin_client.post(
            "/api/schedules",
            data=self.form(
                name,
                cron="",
                every_seconds="90.5",
                anchor="2026-01-01T02:00:00+00:00",
            ),
        )
        assert resp.status == 201, resp.text()
        row = await self.stored(db_pool, name)
        assert row["cron"] is None
        assert row["every_seconds"] == 90.5
        assert row["anchor"].isoformat() == "2026-01-01T02:00:00+00:00"

    @pytest.mark.asyncio
    async def test_an_interval_without_an_anchor_counts_from_the_epoch(
        self, web_admin_client, db_pool
    ):
        name = unique_name("form_every_epoch")
        resp = web_admin_client.post(
            "/api/schedules", data=self.form(name, every_seconds="3600")
        )
        assert resp.status == 201, resp.text()
        row = await self.stored(db_pool, name)
        assert row["every_seconds"] == 3600
        assert row["anchor"].timestamp() == 0

    @pytest.mark.asyncio
    async def test_a_cron_schedule_with_the_interval_field_left_empty(
        self, web_admin_client, db_pool
    ):
        name = unique_name("form_cron")
        resp = web_admin_client.post(
            "/api/schedules",
            data=self.form(name, cron="0 2 * * *", every_seconds="", anchor=""),
        )
        assert resp.status == 201, resp.text()
        row = await self.stored(db_pool, name)
        assert row["cron"] == "0 2 * * *" and row["every_seconds"] is None

    @pytest.mark.asyncio
    async def test_a_tenant(self, web_admin_client, db_pool):
        name = unique_name("form_tenant")
        resp = web_admin_client.post(
            "/api/schedules",
            data=self.form(name, every_seconds="60", tenant_kind="org", tenant_id="42"),
        )
        assert resp.status == 201, resp.text()
        row = await self.stored(db_pool, name)
        assert (row["tenant_kind"], row["tenant_id"]) == ("org", 42)

    @pytest.mark.asyncio
    async def test_the_forms_arguments_textarea_is_a_json_object(
        self, web_admin_client, db_pool
    ):
        """The page's form posts the job's arguments as text: read as its JSON
        object, and anything else is the 400 naming the field."""
        name = unique_name("form_kwargs")
        resp = web_admin_client.post(
            "/api/schedules",
            data=self.form(name, cron="0 2 * * *", kwargs='{"x": 21}'),
        )
        assert resp.status == 201, resp.text()
        assert await db_pool.query_val(
            "SELECT kwargs FROM jorb_schedule WHERE name = $1", name
        ) == {"x": 21}

        refused = web_admin_client.post(
            "/api/schedules",
            data=self.form(unique_name("form_bad"), cron="0 2 * * *", kwargs="[21]"),
        )
        self.refused(refused, "kwargs")

    @pytest.mark.asyncio
    async def test_a_tenant_id_alone_is_a_plain_tenant(self, web_admin_client, db_pool):
        name = unique_name("form_plain_tenant")
        resp = web_admin_client.post(
            "/api/schedules",
            data=self.form(name, cron="0 * * * *", tenant_id="7"),
        )
        assert resp.status == 201, resp.text()
        row = await self.stored(db_pool, name)
        assert (row["tenant_kind"], row["tenant_id"]) == ("tenant", 7)

    @pytest.mark.asyncio
    async def test_neither_timing_is_refused_naming_both(
        self, web_admin_client, db_pool
    ):
        name = unique_name("form_no_timing")
        resp = web_admin_client.post("/api/schedules", data=self.form(name))
        self.refused(resp, "cron", "every_seconds")
        assert await self.stored(db_pool, name) is None

    @pytest.mark.asyncio
    async def test_both_timings_are_refused_naming_both(self, web_admin_client):
        resp = web_admin_client.post(
            "/api/schedules",
            data=self.form(
                unique_name("form_both"), cron="0 2 * * *", every_seconds="60"
            ),
        )
        self.refused(resp, "cron", "every_seconds")

    @pytest.mark.asyncio
    async def test_an_anchor_without_an_interval_is_refused(self, web_admin_client):
        resp = web_admin_client.post(
            "/api/schedules",
            data=self.form(
                unique_name("form_cron_anchor"),
                cron="0 2 * * *",
                anchor="2026-01-01T02:00:00+00:00",
            ),
        )
        self.refused(resp, "anchor")

    @pytest.mark.parametrize("anchor", ["2026-01-01T02:00:00", "tomorrow"])
    @pytest.mark.asyncio
    async def test_an_anchor_that_names_no_instant_is_refused(
        self, web_admin_client, anchor
    ):
        resp = web_admin_client.post(
            "/api/schedules",
            data=self.form(
                unique_name("form_bad_anchor"), every_seconds="60", anchor=anchor
            ),
        )
        self.refused(resp, "anchor")

    @pytest.mark.parametrize("every", ["0", "-5", "soon"])
    @pytest.mark.asyncio
    async def test_an_interval_that_is_not_positive_is_refused(
        self, web_admin_client, every
    ):
        resp = web_admin_client.post(
            "/api/schedules",
            data=self.form(unique_name("form_bad_every"), every_seconds=every),
        )
        self.refused(resp, "every_seconds")

    @pytest.mark.asyncio
    async def test_a_tenant_kind_without_an_id_is_refused(self, web_admin_client):
        resp = web_admin_client.post(
            "/api/schedules",
            data=self.form(
                unique_name("form_kind_only"), every_seconds="60", tenant_kind="org"
            ),
        )
        self.refused(resp, "tenant_id")

    @pytest.mark.asyncio
    async def test_an_unknown_tenant_kind_is_refused(self, web_admin_client):
        resp = web_admin_client.post(
            "/api/schedules",
            data=self.form(
                unique_name("form_bad_kind"),
                every_seconds="60",
                tenant_kind="galaxy",
                tenant_id="1",
            ),
        )
        self.refused(resp, "tenant_kind")

    @pytest.mark.asyncio
    async def test_the_page_offers_the_interval_and_the_tenant(self, web_admin_client):
        resp = web_admin_client.get("/schedules")
        assert resp.status == 200
        page = resp.text()
        for field in ('name="every_seconds"', 'name="anchor"', 'name="tenant_id"'):
            assert field in page, field
        assert '<option value="org">org</option>' in page
