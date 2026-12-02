"""Hostile-input and boundary hardening for the web admin HTTP surface.

``tests/test_web_admin.py`` covers the happy paths and a couple of XSS spot
checks. This file covers the adversarial ones:

1. Stored XSS as a *property* over every HTML-rendering endpoint (the endpoint
   list is derived from the router, so a new HTML surface fails the audit).
2. Prometheus exposition-format injection through label values.
3. /metrics cardinality with many queues.
4. Pool behavior under concurrent requests (acquire/release leaks).
5. The exact status code every JSON endpoint returns for missing ids and
   malformed query parameters — including the ones that are 500s today.

The web admin is served by the platform front behind its sign-in; every
assertion below is made by a signed-in OPERATOR (the role that may read and
act), because what is hardened here is what such a caller can send.
``test_front_access.py`` holds who may call at all; ``test_ws_hardening.py``
is the equivalent specification of the websocket surface.
"""

from __future__ import annotations

import asyncio
import html
import re
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import pytest
import pytest_asyncio
from hyperdjango.conf import get_setting
from hyperdjango.database import Database
from hyperdjango.db import QueryCanceled
from hyperdjango.immortal import immortal
from hyperdjango.jobs import web_admin
from hyperdjango.jobs.enqueue_rules import DEFAULT_PRIORITY_CEILING
from hyperdjango.jobs.front import FrontSettings
from hyperdjango.jobs.web_admin import (
    MAX_QUEUE_NAME_LENGTH,
    MAX_SCHEDULE_DESCRIPTION_LENGTH,
    MAX_SCHEDULE_NAME_LENGTH,
    MAX_SINCE_HOURS,
    REQUEST_STATEMENT_TIMEOUT_SECONDS,
    WebAdminSettings,
    admin_api,
)
from hyperdjango.limits import max_limit, max_offset
from hyperdjango.threadstart import ContextIsolatingExecutor
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from pyjobby_tests.utils.front import FrontClient, FrontHarness, Role

# =============================================================================
# Harness
# =============================================================================


@dataclass
class Harness:
    """The front plus a client signed in to it as an operator."""

    front: FrontHarness
    client: FrontClient


@pytest_asyncio.fixture
async def web(front: FrontHarness) -> AsyncIterator[Harness]:
    """The front in process (conftest's ``front``: the metric collectors
    bound to the same database) and an operator's client for it."""
    yield Harness(front=front, client=await front.client(Role.OPERATOR))


# =============================================================================
# Hostile string generation
# =============================================================================

# Hand-picked payloads: HTML/attribute breakouts, entity confusion, quoting,
# newlines (Prometheus line injection), unicode look-alikes and control chars.
# NUL and lone surrogates are deliberately absent: PostgreSQL TEXT rejects NUL
# and orjson rejects lone surrogates, so they are not reachable input.
HOSTILE_SNIPPETS = (
    "<script>alert(1)</script>",
    '"><script>x</script>',
    "</td></tr></table>",
    "<img src=x onerror=alert(1)>",
    "<svg/onload=alert(1)>",
    "javascript:alert(1)",
    "' onmouseover='alert(1)",
    '" onmouseover="alert(1)',
    "&",
    "&amp;",
    "&lt;",
    "<",
    ">",
    '"',
    "'",
    "\\",
    '\\"',
    "\n",
    "\r\n",
    "\t",
    "\x1b[31m",
    "😀",
    "＜script＞",
    "{{7*7}}",
    "${jndi:ldap://x}",
)

SAFE_CHARS = st.characters(exclude_characters="\x00", exclude_categories=("Cs",))

hostile_text = st.one_of(
    st.sampled_from(HOSTILE_SNIPPETS),
    st.lists(st.sampled_from(HOSTILE_SNIPPETS), min_size=1, max_size=3).map("".join),
    st.text(alphabet=SAFE_CHARS, min_size=1, max_size=24),
)

HYPOTHESIS_SETTINGS = settings(
    max_examples=15,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)


def marked(hostile: str) -> str:
    """Sandwich `hostile` between two copies of a unique alphanumeric marker.

    The marker makes substring assertions exact: without it, checking that the
    raw value ``&`` is absent from a page is meaningless (``&lt;`` contains it),
    and checking a bare ``<script>`` cannot distinguish this row from another
    test's. With markers on both sides, the raw form is never a substring of
    the escaped form (``m&m`` is not inside ``m&amp;m``).
    """
    m = f"x{uuid.uuid4().hex[:10]}"
    return f"{m}{hostile}{m}"


def assert_html_escaped(body: str, value: str, where: str) -> None:
    """The escaped form of `value` is rendered and the raw form never is."""
    escaped = html.escape(value)
    # The templates escape through MarkupSafe (jinja2 autoescape), which
    # writes the two quote characters as the numeric references `&#34;`/`&#39;`
    # where html.escape writes `&quot;`/`&#x27;`. Same characters, same
    # neutralization, different spelling -- so compare on a body normalized to
    # html.escape's spelling. Only the escaped form is normalized: the
    # raw-value assertion below still runs against the bytes actually served.
    normalized = body.replace("&#34;", "&quot;").replace("&#39;", "&#x27;")
    assert escaped in normalized, f"{where}: escaped form of {value!r} is missing"
    if escaped != value:
        assert value not in body, (
            f"{where}: RAW hostile value {value!r} rendered unescaped (XSS)"
        )


# =============================================================================
# 1. XSS: enumerate the HTML surface from the router, then prove escaping
# =============================================================================

# Pages built from string literals only (no DB values reach them).
STATIC_HTML_PAGES = {
    "/",
    "/jobs",
    "/queues",
    "/workers",
    "/dead-letters",
    "/schedules",
    "/dags",
    "/backfills",
    "/assets",
}

# Endpoints that render DB values into HTML fragments (htmx targets). Every one
# of these is exercised by a property test below.
DB_HTML_FRAGMENT_PATHS = {
    "/api/jobs",
    "/api/queues",
    "/api/circuits",
    "/api/workers",
    "/api/workers/stats",
    "/api/dead-letters",
    "/api/stats",
    "/api/schedules",
    "/api/dags",
    "/api/backfills",
    "/api/assets",
}

# The live dashboard: a packaged page, no DB value rendered into it (the feed
# fills it in the browser, over /ws).
DASHBOARD_PAGE = "/live"

AUDITED_HTML_URLS = (
    STATIC_HTML_PAGES
    | {f"{p}?format=html" for p in STATIC_HTML_PAGES}
    | {f"{p}?format=html" for p in DB_HTML_FRAGMENT_PATHS}
    | {DASHBOARD_PAGE, f"{DASHBOARD_PAGE}?format=html"}
)

# (/metrics is not PyJobby's handler: it is the platform's scrape-token-gated
# scrape, app.mount_metrics, audited where the gate is.)
EXPECTED_STATIC_GET_ROUTES = [
    "/",
    "/api/asset-freshness-misses",
    "/api/assets",
    "/api/backfills",
    "/api/circuits",
    "/api/dags",
    "/api/dead-letters",
    "/api/jobs",
    "/api/live",
    "/api/queues",
    "/api/schedules",
    "/api/sla-misses",
    "/api/stats",
    "/api/workers",
    "/api/workers/stats",
    "/assets",
    "/backfills",
    "/dags",
    "/dead-letters",
    "/jobs",
    "/live",
    "/queues",
    "/schedules",
    "/workers",
]


class TestHTMLSurfaceEnumeration:
    """The set of HTML-rendering endpoints is derived from the router."""

    def test_static_get_routes_are_exactly_the_audited_set(self, web: Harness):
        """Adding a GET route without a path parameter must update this list.

        PyJobby's routes only: the front also serves the platform's (sign-in,
        health, docs), whose pages are the platform's to audit."""
        static_gets = sorted(
            {
                r.pattern
                for r in web.front.app.router.routes()
                if r.method == "GET"
                and "{" not in r.pattern
                and r.handler.__module__.startswith("hyperdjango.jobs.")
            }
        )
        assert static_gets == EXPECTED_STATIC_GET_ROUTES

    @pytest.mark.asyncio
    async def test_every_html_response_is_in_the_audited_set(self, web: Harness):
        """Probe every static GET route (plain and format=html); anything that
        answers text/html must be a URL the XSS property tests cover."""
        seen_html: set[str] = set()
        for path in EXPECTED_STATIC_GET_ROUTES:
            for url in (path, f"{path}?format=html"):
                resp = web.client.get(url)
                assert resp.status == 200, f"{url} -> {resp.status}"
                if resp.headers["content-type"].startswith("text/html"):
                    seen_html.add(url)

        assert seen_html <= AUDITED_HTML_URLS, (
            f"unaudited HTML endpoints: {sorted(seen_html - AUDITED_HTML_URLS)}"
        )
        # And every audited URL really does render HTML (no dead entries).
        assert seen_html == AUDITED_HTML_URLS

    @pytest.mark.asyncio
    async def test_parameterized_endpoints_are_json_only(
        self, web: Harness, db_pool: Database
    ):
        """Per-id endpoints never render HTML, even when asked to: they cannot
        be an XSS sink. One that declares its query refuses the ``format`` it
        does not read (a JSON 400 naming it); one that reads no query answers
        JSON."""
        conn = db_pool
        job_id = await conn.query_val("""
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('JsonOnly', '{}', 'json_only_q', 100, 'dead_lettered')
            RETURNING id
        """)
        schedule_name = f"json_only_{uuid.uuid4().hex[:8]}"
        await conn.execute(
            """
            INSERT INTO jorb_schedule (name, job_name, cron, queue, next_run_at)
            VALUES ($1, 'JsonOnly', '0 * * * *', 'test',
                    NOW() + INTERVAL '1 hour')
            """,
            schedule_name,
        )

        for url in (
            f"/api/jobs/{job_id}?format=html",
            f"/api/jobs/{job_id}/history?format=html",
            f"/api/jobs/{job_id}/steps?format=html",
            "/api/queues/json_only_q/stats?format=html",
            f"/api/schedules/{schedule_name}?format=html",
            f"/api/schedules/{schedule_name}/history?format=html",
        ):
            resp = web.client.get(url)
            assert resp.headers["content-type"].startswith("application/json"), url
            assert resp.status == 200 or (
                resp.status == 400 and "format" in resp.json()["errors"]
            ), f"{url} -> {resp.status} {resp.text()[:200]}"


@pytest.mark.hypothesis
class TestStoredXSSProperties:
    """Property: no DB-sourced value ever reaches HTML unescaped."""

    @HYPOTHESIS_SETTINGS
    @given(job_name=hostile_text, queue=hostile_text)
    @pytest.mark.asyncio
    async def test_jobs_fragment_escapes_job_name_and_queue(
        self, web: Harness, db_pool: Database, job_name: str, queue: str
    ):
        """/api/jobs?format=html escapes job_name and queue."""
        job_name_value = marked(job_name)
        queue_value = marked(queue)
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ($1, '{}', $2, 100, 'queued')
            """,
            job_name_value,
            queue_value,
        )

        resp = web.client.get("/api/jobs?format=html&limit=200")
        assert resp.status == 200
        body = resp.text()
        assert_html_escaped(body, job_name_value, "/api/jobs job_name")
        assert_html_escaped(body, queue_value, "/api/jobs queue")

    @HYPOTHESIS_SETTINGS
    @given(queue=hostile_text)
    @pytest.mark.asyncio
    async def test_queues_fragment_escapes_queue_name(
        self, web: Harness, db_pool: Database, queue: str
    ):
        """/api/queues?format=html escapes queue names in the table body."""
        queue_value = marked(queue)
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('QueuesFragment', '{}', $1, 100, 'queued')
            """,
            queue_value,
        )

        resp = web.client.get("/api/queues?format=html")
        assert resp.status == 200
        body = resp.text()
        assert_html_escaped(body, queue_value, "/api/queues queue")

    @HYPOTHESIS_SETTINGS
    @given(job_name=hostile_text, queue=hostile_text)
    @pytest.mark.asyncio
    async def test_circuits_fragment_escapes_queue_and_job_name(
        self, web: Harness, db_pool: Database, job_name: str, queue: str
    ):
        """/api/circuits?format=html escapes the circuit's queue and class."""
        job_name_value = marked(job_name)
        queue_value = marked(queue)
        await db_pool.execute(
            "INSERT INTO jorb_circuit (queue, job_name, state, failure_count, "
            "opened_at) VALUES ($1, $2, 'open', 3, now())",
            queue_value,
            job_name_value,
        )

        resp = web.client.get("/api/circuits?format=html")
        assert resp.status == 200
        body = resp.text()
        assert_html_escaped(body, job_name_value, "/api/circuits job_name")
        assert_html_escaped(body, queue_value, "/api/circuits queue")

    @HYPOTHESIS_SETTINGS
    @given(job_name=hostile_text, error_message=hostile_text)
    @pytest.mark.asyncio
    async def test_dead_letters_fragment_escapes_class_and_error_message(
        self,
        web: Harness,
        db_pool: Database,
        job_name: str,
        error_message: str,
    ):
        """/api/dead-letters?format=html escapes job_name and error_message."""
        job_name_value = marked(job_name)
        error_value = marked(error_message)
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state,
                              error_count, error_message)
            VALUES ($1, '{}', 'dead_letters_xss', 100, 'dead_lettered', 1, $2)
            """,
            job_name_value,
            error_value,
        )

        resp = web.client.get("/api/dead-letters?format=html&limit=200")
        assert resp.status == 200
        body = resp.text()
        assert_html_escaped(body, job_name_value, "/api/dead-letters job_name")
        # error_message is truncated at 120 chars before escaping; the marked
        # values here are far shorter, so the whole value must be present.
        assert len(error_value) < 120
        assert_html_escaped(body, error_value, "/api/dead-letters error_message")

    @HYPOTHESIS_SETTINGS
    @given(name=hostile_text, description=hostile_text, cron=hostile_text)
    @pytest.mark.asyncio
    async def test_schedules_fragment_escapes_all_text_columns(
        self,
        web: Harness,
        db_pool: Database,
        name: str,
        description: str,
        cron: str,
    ):
        """/api/schedules?format=html escapes name, description, cron,
        queue — including inside the hx-confirm attribute."""
        name_value = marked(name)
        description_value = marked(description)
        cron_value = marked(cron)
        queue_value = marked("q")
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb_schedule
                (name, description, job_name, cron, queue, next_run_at)
            VALUES ($1, $2, 'SchedXss', $3, $4, NOW() + INTERVAL '1 hour')
            """,
            name_value,
            description_value,
            cron_value,
            queue_value,
        )

        resp = web.client.get("/api/schedules?format=html")
        assert resp.status == 200
        body = resp.text()
        assert_html_escaped(body, name_value, "/api/schedules name")
        assert_html_escaped(body, description_value, "/api/schedules description")
        assert_html_escaped(body, cron_value, "/api/schedules cron")
        assert_html_escaped(body, queue_value, "/api/schedules queue")

    @HYPOTHESIS_SETTINGS
    @given(host=hostile_text, queue=hostile_text, job_name=hostile_text)
    @pytest.mark.asyncio
    async def test_workers_fragment_escapes_host_queue_and_current_job(
        self,
        web: Harness,
        db_pool: Database,
        host: str,
        queue: str,
        job_name: str,
    ):
        """/api/workers?format=html escapes worker host/queue and the claimed
        job's class."""
        host_value = marked(host)
        queue_value = marked(queue)
        job_name_value = marked(job_name)
        conn = db_pool
        worker_id = await conn.query_val(
            """
            INSERT INTO jorb_worker (host, pid, queue)
            VALUES ($1, 4242, $2) RETURNING id
            """,
            host_value,
            queue_value,
        )
        await conn.execute(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state, worker_id)
            VALUES ($1, '{}', $2, 100, 'running', $3)
            """,
            job_name_value,
            queue_value,
            worker_id,
        )

        resp = web.client.get("/api/workers?format=html")
        assert resp.status == 200
        body = resp.text()
        assert_html_escaped(body, host_value, "/api/workers host")
        assert_html_escaped(body, queue_value, "/api/workers queue")
        assert_html_escaped(body, job_name_value, "/api/workers current_job_name")

    @HYPOTHESIS_SETTINGS
    @given(name=hostile_text, description=hostile_text, queue=hostile_text)
    @pytest.mark.asyncio
    async def test_dags_and_backfills_fragments_escape_every_text_column(
        self,
        web: Harness,
        db_pool: Database,
        name: str,
        description: str,
        queue: str,
    ):
        """/api/dags?format=html and /api/backfills?format=html escape a
        definition's name, description and queue (a row written by any
        process -- the declaration checks the name, the table does not)."""
        name_value = marked(name)
        description_value = marked(description)
        queue_value = marked(queue)
        definition = await db_pool.query_val(
            """
            INSERT INTO jorb_dag_definition (name, queue, description, spec, spec_hash)
            VALUES ($1, $2, $3, '{"nodes": [], "edges": []}', 'xss')
            RETURNING id
            """,
            name_value,
            queue_value,
            description_value,
        )
        await db_pool.execute(
            """
            INSERT INTO jorb_backfill (definition_id, range_start, range_end, cron,
                                       max_active_runs, total_ticks)
            VALUES ($1, now(), now(), '0 2 * * *', 1, 1)
            """,
            definition,
        )
        dags = web.client.get("/api/dags?format=html")
        assert dags.status == 200
        for value, column in (
            (name_value, "name"),
            (description_value, "description"),
            (queue_value, "queue"),
        ):
            assert_html_escaped(dags.text(), value, f"/api/dags {column}")
        backfills = web.client.get("/api/backfills?format=html")
        assert backfills.status == 200
        assert_html_escaped(backfills.text(), name_value, "/api/backfills dag_name")

    @HYPOTHESIS_SETTINGS
    @given(group=hostile_text, description=hostile_text, text=hostile_text)
    @pytest.mark.asyncio
    async def test_asset_fragments_escape_every_text_column(
        self,
        web: Harness,
        db_pool: Database,
        group: str,
        description: str,
        text: str,
    ):
        """/api/assets?format=html and one asset's detail and partition grid
        escape what job code and any process write: an asset's group and
        description, a materialization's data and code versions and metadata,
        a check's description, an automation decision's reason, a partition
        key (rows written by any process -- the declaration checks the key,
        the table does not)."""
        group_value = marked(group)
        description_value = marked(description)
        text_value = marked(text)
        key = f"xss_{uuid.uuid4().hex[:8]}"
        await db_pool.execute(
            """
            INSERT INTO jorb_asset (key, group_name, description, queue, job_name,
                                    origin, partitions)
            VALUES ($1, $2, $3, 'xss_assets', 'asset:' || $1, 'xss',
                    jsonb_build_object('kind', 'dynamic', 'name', $1::text))
            """,
            key,
            group_value,
            description_value,
        )
        await db_pool.execute(
            "INSERT INTO jorb_asset_partition (partitions_name, key) VALUES ($1, $2)",
            key,
            text_value[:200],
        )
        event = await db_pool.query_val(
            """
            INSERT INTO jorb_asset_event (asset_key, asset_partition, kind,
                                          data_version, code_version, metadata)
            VALUES ($1, $2, 'materialization', $3, $3, jsonb_build_object('v', $3::text))
            RETURNING id
            """,
            key,
            text_value[:200],
            text_value,
        )
        await db_pool.execute(
            """
            INSERT INTO jorb_asset_check (asset_key, name, job_name, description)
            VALUES ($1, 'xss_check', 'asset_check:x', $2)
            """,
            key,
            text_value,
        )
        await db_pool.execute(
            """
            INSERT INTO jorb_asset_check_result (event_id, asset_key, check_name,
                                                 passed, description)
            VALUES ($1, $2, 'xss_check', FALSE, $3)
            """,
            event,
            key,
            text_value,
        )
        await db_pool.execute(
            """
            INSERT INTO jorb_automation_decision (consumer_kind, consumer_name,
                condition, fired, reason, decision_key)
            VALUES ('asset', $1, 'eager', FALSE, $2, $1 || ':xss')
            """,
            key,
            text_value,
        )
        catalog = web.client.get("/api/assets?format=html")
        assert catalog.status == 200
        assert_html_escaped(catalog.text(), group_value, "/api/assets group")
        assert_html_escaped(
            catalog.text(), description_value, "/api/assets description"
        )
        detail = web.client.get(f"/api/assets/{key}?format=html")
        assert detail.status == 200
        for column in ("data_version", "metadata", "check description", "reason"):
            assert_html_escaped(detail.text(), text_value, f"asset detail {column}")
        grid = web.client.get(f"/api/assets/{key}/partitions?format=html")
        assert grid.status == 200
        assert_html_escaped(grid.text(), text_value[:200], "partition grid key")

    @HYPOTHESIS_SETTINGS
    @given(node=hostile_text, error_message=hostile_text, line=hostile_text)
    @pytest.mark.asyncio
    async def test_run_job_and_log_fragments_escape_node_error_and_lines(
        self,
        web: Harness,
        db_pool: Database,
        node: str,
        error_message: str,
        line: str,
    ):
        """The run fragment (graph, gantt rows, an operator's per-node forms),
        the job's detail and its log fragment escape a node's name, a job's
        error and a logged line: all written by job code."""
        node_value = marked(node)
        error_value = marked(error_message)
        line_value = marked(line)
        dag_id = await db_pool.query_val(
            "INSERT INTO jorb_dag (name, state) VALUES ('xss', 'running') RETURNING id"
        )
        job_id = await db_pool.query_val(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state, dag_id,
                              dag_node, error_message, error_count)
            VALUES ('app.jobs.X', '{}', 'xss_runs', 100, 'dead_lettered', $1, $2,
                    $3, 1)
            RETURNING id
            """,
            dag_id,
            node_value,
            error_value,
        )
        await db_pool.execute(
            "INSERT INTO jorb_log (job_id, attempt, seq, level, message, logged_at) "
            "VALUES ($1, 1, 1, 'INFO', $2, now())",
            job_id,
            line_value,
        )
        run = web.client.get(f"/api/dag-runs/{dag_id}?format=html")
        assert run.status == 200
        assert_html_escaped(run.text(), node_value, "/api/dag-runs node")
        assert_html_escaped(run.text(), error_value, "/api/dag-runs error")
        detail = web.client.get(f"/api/jobs/{job_id}/detail")
        assert detail.status == 200
        assert_html_escaped(detail.text(), error_value, "/api/jobs/detail error")
        logs = web.client.get(f"/api/jobs/{job_id}/logs?format=html")
        assert logs.status == 200
        assert_html_escaped(logs.text(), line_value, "/api/jobs/logs line")


# =============================================================================
# 2. /metrics — Prometheus exposition format under hostile labels
# =============================================================================

METRIC_NAMES = {
    "hyperdjango_jobs_by_state",
    "hyperdjango_jobs_backlog_oldest_age_seconds",
    "hyperdjango_jobs_backlog_depth",
    "hyperdjango_jobs_queue_paused",
    "hyperdjango_jobs_workers_live",
    # live workers that are claiming nothing (abandoned job threads fill
    # their pool), and the worst worker's count -- both fleet-wide scalars,
    # deliberately unlabelled: a per-worker label would grow with the fleet
    "hyperdjango_jobs_workers_not_claiming",
    "hyperdjango_jobs_worker_job_threads_abandoned_max",
    # windowed job-outcome gauges (see tests/test_metrics_scrape_cost.py for
    # why the three *_total series they replaced could not stay counters)
    "hyperdjango_jobs_started_recent",
    "hyperdjango_jobs_terminal_recent",
    "hyperdjango_jobs_duration_seconds",
    # the one cumulative counter, sourced from the job id sequence
    "hyperdjango_jobs_enqueued_total",
    # counted in process by the workers (hyperdjango.jobs.metrics): an
    # unlabelled counter, so every scrape carries it
    "hyperdjango_jobs_attempts_superseded_total",
    # ...and by the scheduler (schedules it disabled) and a process fleet
    # (worker processes it restarted): unlabelled the same way
    "hyperdjango_jobs_schedules_disabled_total",
    "hyperdjango_jobs_fleet_worker_restarts_total",
    # ...and by the monitor's run-timeout deadline (DAG runs it failed)
    "hyperdjango_jobs_dag_runs_timed_out_total",
    # ...and by the workers writing attempt logs (lines past the cap, writes
    # that failed)
    "hyperdjango_jobs_attempt_log_lines_dropped_total",
    "hyperdjango_jobs_attempt_log_write_failures_total",
    # ...and by the monitor's freshness deadline (assets late past their
    # freshness policy)
    "hyperdjango_jobs_asset_freshness_missed_total",
    # platform-health gauges (no queue label)
    "hyperdjango_jobs_inflight",
    "hyperdjango_jobs_stuck",
    "hyperdjango_jobs_inflight_oldest_age_seconds",
    "hyperdjango_jobs_notify_queue_usage_ratio",
    # footprint gauges (labelled by table, never by queue)
    "hyperdjango_jobs_table_total_bytes",
    "hyperdjango_jobs_table_bytes",
    "hyperdjango_jobs_table_index_bytes",
    "hyperdjango_jobs_table_live_tuples",
    "hyperdjango_jobs_table_dead_tuples",
    "hyperdjango_jobs_table_dead_tuple_ratio",
}

#: The labelled counters counted in process (by the workers, the monitor and
#: the client, hyperdjango.jobs.metrics): a scrape carries one only once it
#: was bumped, so they are legitimate names, not part of the exact set.
IN_PROCESS_LABELLED = {
    "hyperdjango_jobs_claimed_total",
    "hyperdjango_jobs_attempts_total",
    "hyperdjango_jobs_hook_errors_total",
    "hyperdjango_jobs_owner_limit_refusals_total",
    "hyperdjango_jobs_owner_admission_timeouts_total",
    "hyperdjango_jobs_monitor_sweep_failures_total",
    "hyperdjango_jobs_housekeeping_pass_failures_total",
    "hyperdjango_jobs_schedule_firing_failures_total",
    "hyperdjango_jobs_schedule_skips_total",
    "hyperdjango_jobs_fleet_worker_deaths_total",
    "hyperdjango_jobs_operator_actions_total",
}

# Series that carry a queue label, and therefore multiply with the number of
# distinct queue names. The hostile-label tests count them: a queue name is
# attacker-controlled, so every one of these is a place a forged line could
# appear.
QUEUE_LABELLED_FOR_ONE_QUEUED_JOB = (
    "hyperdjango_jobs_backlog_depth",
    "hyperdjango_jobs_by_state",
    "hyperdjango_jobs_backlog_oldest_age_seconds",
)

# name{labels} value  — labels are a quoted-string soup we only split loosely,
# because the point of the check is that no line can be forged at all.
SAMPLE_RE = immortal(
    re.compile(
        r"^(?P<name>[a-zA-Z_:][a-zA-Z0-9_:]*)"
        r"(?:\{(?P<labels>.*)\})?"
        r" (?P<value>-?(?:\d+(?:\.\d+)?(?:[eE][-+]?\d+)?|NaN|\+Inf|-Inf))\Z"
    )
)


def prom_escape(value: str) -> str:
    """Independent re-implementation of the exposition label escaping."""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def parse_exposition(body: str) -> list[tuple[str, str]]:
    """Parse the body into pyjobby's (metric_name, labels) samples, failing on
    any line that is not a comment or a well-formed sample.

    The exposition is the platform's, so the telemetry registry's own
    ``hyperdjango_*`` series lead it; every ``hyperdjango_jobs_*`` name must
    be one of the job engine's -- a forged line would show up as an unknown
    name."""
    samples: list[tuple[str, str]] = []
    lines = body.split("\n")
    assert lines[-1] == "", "exposition body must end with a newline"
    for line in lines[:-1]:
        if line.startswith("#"):
            assert re.match(r"^# (HELP|TYPE) [a-zA-Z_:][a-zA-Z0-9_:]* ", line), (
                f"malformed comment line: {line!r}"
            )
            continue
        m = SAMPLE_RE.match(line)
        assert m, f"line is not a valid Prometheus sample: {line!r}"
        name = m.group("name")
        if name.startswith("hyperdjango_") and not name.startswith("hyperdjango_jobs_"):
            continue
        assert name in METRIC_NAMES | IN_PROCESS_LABELLED, (
            f"unknown/forged metric name {name!r} in {line!r}"
        )
        samples.append((name, m.group("labels") or ""))
    return samples


class TestPrometheusExposition:
    """Label values are attacker-controlled (queue names); the exposition
    format must survive them."""

    @pytest.mark.asyncio
    async def test_newline_in_queue_name_cannot_forge_a_metric_line(
        self, web: Harness, db_pool: Database
    ):
        """A queue named so as to inject a whole extra sample line produces
        exactly one line, with the injection escaped inline."""
        marker = f"x{uuid.uuid4().hex[:10]}"
        nasty = f'{marker}"\nhyperdjango_jobs_by_state{{queue="forged"}} 999\n{marker}'
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('PromInject', '{}', $1, 100, 'queued')
            """,
            nasty,
        )

        resp = web.client.scrape()
        assert resp.status == 200
        body = resp.text()

        # Nothing forged: the escaped label keeps a backslash before every
        # quote, so the forged label text cannot appear.
        assert 'queue="forged"' not in body
        assert "\\nforged" not in body  # sanity: name is not split either
        assert f'queue="{prom_escape(nasty)}"' in body

        marked_lines = [ln for ln in body.split("\n") if marker in ln]
        # Exactly the queue-labelled series mention this queue: the job is
        # queued and due, so it is backlog as well as state (no jorb_queue
        # control row exists, so the paused gauge does not appear).
        assert len(marked_lines) == len(QUEUE_LABELLED_FOR_ONE_QUEUED_JOB), marked_lines
        names = sorted(ln.split("{", 1)[0] for ln in marked_lines)
        assert names == sorted(QUEUE_LABELLED_FOR_ONE_QUEUED_JOB)
        parse_exposition(body)

    @HYPOTHESIS_SETTINGS
    @given(queue=hostile_text)
    @pytest.mark.hypothesis
    @pytest.mark.asyncio
    async def test_hostile_queue_name_yields_exactly_the_expected_lines(
        self, web: Harness, db_pool: Database, queue: str
    ):
        """Property: whatever the queue name, it contributes exactly the
        expected number of sample lines and every line stays parseable."""
        queue_value = marked(queue)
        marker = queue_value[:11]
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('PromProp', '{}', $1, 100, 'queued')
            """,
            queue_value,
        )

        resp = web.client.scrape()
        assert resp.status == 200
        body = resp.text()

        parse_exposition(body)
        marked_lines = [ln for ln in body.split("\n") if marker in ln]
        assert len(marked_lines) == len(QUEUE_LABELLED_FOR_ONE_QUEUED_JOB), marked_lines
        assert (
            f'hyperdjango_jobs_by_state{{queue="{prom_escape(queue_value)}",'
            f'state="queued"}} 1'
        ) in body
        assert (
            f'hyperdjango_jobs_backlog_depth{{queue="{prom_escape(queue_value)}"}} 1'
        ) in body

    @pytest.mark.asyncio
    async def test_one_line_per_series_and_stable_names(
        self, web: Harness, db_pool: Database, unique_queue: str
    ):
        """Every (name, labels) series appears at most once, and the metric
        name/label set is exactly the documented one."""
        conn = db_pool
        job_id = await conn.query_val(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('SeriesJob', '{}', $1, 100, 'queued') RETURNING id
            """,
            unique_queue,
        )
        await conn.execute("UPDATE jorb SET state = 'running' WHERE id = $1", job_id)
        await conn.execute(
            """
            UPDATE jorb SET state = 'finished',
                            started_at = now() - interval '5 seconds',
                            finished_at = now()
            WHERE id = $1
            """,
            job_id,
        )
        # A second job that stays queued (oldest-queued gauge) and a third
        # that crashes (dead_lettered counter) so every metric family is present.
        await conn.execute(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('SeriesJob', '{}', $1, 100, 'queued')
            """,
            unique_queue,
        )
        crash_id = await conn.query_val(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('SeriesJob', '{}', $1, 100, 'queued') RETURNING id
            """,
            unique_queue,
        )
        await conn.execute("UPDATE jorb SET state = 'running' WHERE id = $1", crash_id)
        await conn.execute(
            "UPDATE jorb SET state = 'dead_lettered' WHERE id = $1", crash_id
        )
        await conn.execute(
            "INSERT INTO jorb_queue (name, paused) VALUES ($1, TRUE)", unique_queue
        )
        await conn.execute("""
            INSERT INTO jorb_worker (host, pid, queue)
            VALUES ('series_host', 31337, 'default')
        """)

        resp = web.client.scrape()
        body = resp.text()
        samples = parse_exposition(body)

        assert len(samples) == len(set(samples)), (
            f"duplicate series: {[s for s in samples if samples.count(s) > 1]}"
        )
        names = {name for name, _ in samples}
        assert names == METRIC_NAMES, f"metric names drifted: {sorted(names)}"

        # HELP/TYPE appear exactly once per metric name.
        for name in METRIC_NAMES:
            assert body.count(f"# HELP {name} ") == 1, name
            assert body.count(f"# TYPE {name} ") == 1, name

        assert f'hyperdjango_jobs_queue_paused{{queue="{unique_queue}"}} 1' in body
        assert "hyperdjango_jobs_workers_live 1" in body

        # The platform-health gauges carry no queue label at all, so a
        # hostile queue name can never reach them.
        for unlabelled in (
            "hyperdjango_jobs_inflight",
            "hyperdjango_jobs_stuck",
            "hyperdjango_jobs_inflight_oldest_age_seconds",
            "hyperdjango_jobs_notify_queue_usage_ratio",
            "hyperdjango_jobs_enqueued_total",
            # fleet-wide, so no queue label and no per-worker label either
            "hyperdjango_jobs_workers_not_claiming",
            "hyperdjango_jobs_worker_job_threads_abandoned_max",
        ):
            assert [s for s in samples if s[0] == unlabelled] == [(unlabelled, "")], (
                f"{unlabelled} must be a single unlabelled series"
            )

        # Footprint gauges are labelled by table name, which is ours.
        assert sorted(
            labels
            for name, labels in samples
            if name == "hyperdjango_jobs_table_total_bytes"
        ) == [
            'table="jorb"',
            'table="jorb_history"',
            'table="jorb_log"',
            'table="jorb_step"',
            'table="jorb_stream"',
        ]

    @pytest.mark.asyncio
    async def test_cardinality_fifty_queues_all_reported(
        self, web: Harness, db_pool: Database, test_id: str
    ):
        """50 distinct queues are all exposed, one series each.

        NOTE (known scaling consideration): /metrics has no cardinality bound.
        Queue names are free-form and every distinct name creates its own set
        of series, so a system that mints queues dynamically (per tenant, per
        deploy, per request) grows the scrape payload without limit. The
        endpoint is correct here by design; bounding it is an operational
        decision (aggregate, or allowlist queue names) rather than a bug.
        """
        queues = [f"card_{test_id}_{i:03d}" for i in range(50)]
        conn = db_pool
        await conn.execute_many(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('CardJob', '{}', $1, 100, 'queued')
            """,
            [(q,) for q in queues],
        )

        resp = web.client.scrape()
        assert resp.status == 200
        body = resp.text()
        parse_exposition(body)

        for q in queues:
            assert f'hyperdjango_jobs_by_state{{queue="{q}",state="queued"}} 1' in body
        assert body.count("hyperdjango_jobs_backlog_oldest_age_seconds{queue=") == 50
        assert body.count("hyperdjango_jobs_backlog_depth{queue=") == 50


# =============================================================================
# 3. Concurrency on the single shared pool
# =============================================================================

CONCURRENT_URLS = (
    "/api/jobs?limit=5",
    "/api/queues",
    "/api/workers",
    "/api/workers/stats",
    "/api/dead-letters",
    "/api/stats",
    "/api/schedules",
)


class TestConcurrencyAndPoolLifecycle:
    """The process's one Database (here max 10) serves every handler.

    The platform TestClient is synchronous, so concurrency is threads: each
    request runs on its own thread's loop, as the native server runs each on
    a worker thread. They are the platform's executor threads, which take a
    connection per database call and give it back, so a connection still in
    use after a wave is a transaction pin a request leaked."""

    @pytest.mark.asyncio
    async def test_concurrent_requests_all_succeed_and_release_connections(
        self, web: Harness, db_pool: Database, unique_queue: str
    ):
        """40 concurrent requests over 8 endpoints: all 200, and every
        connection a request's transaction pinned is handed back (a leaked
        pin would leave the pool with more connections in use than before
        the burst, then deadlock it)."""
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('ConcJob', '{}', $1, 100, 'queued')
            """,
            unique_queue,
        )
        urls = list(CONCURRENT_URLS) * 5
        assert len(urls) == 5 * len(CONCURRENT_URLS)
        pool = ContextIsolatingExecutor(max_workers=8, thread_name_prefix="web-conc")

        async def wave(paths: list[str]) -> list[int]:
            loop = asyncio.get_running_loop()
            responses = await asyncio.gather(
                *(loop.run_in_executor(pool, web.client.get, u) for u in paths)
            )
            return [r.status for r in responses]

        assert await wave(urls) == [200] * len(urls)
        before = db_pool.pool_stats()
        statuses = await wave(urls)
        assert statuses == [200] * len(urls), dict(zip(urls, statuses, strict=True))

        after = db_pool.pool_stats()
        assert after["total"] <= 10
        assert after["in_use"] == before["in_use"], (
            "connections were not released back to the pool",
            before,
            after,
        )

        # A second wave still works on the same Database.
        assert await wave(list(CONCURRENT_URLS)) == [200] * len(CONCURRENT_URLS)
        pool.shutdown(wait=True)

    @pytest.mark.asyncio
    async def test_requests_leave_the_process_database_open(
        self, web: Harness, database: Database
    ):
        """No request disconnects the Database: the front's lifespan owns it."""
        resp = web.client.get("/api/jobs")
        assert resp.status == 200

        assert database.is_connected
        assert await database.query_val("SELECT 1") == 1


# =============================================================================
# 4. Error handling: exact statuses for missing ids and malformed params
# =============================================================================

MISSING_ID = 987654321
#: A schedule is addressed by its NAME on every route; this one names none.
MISSING_SCHEDULE = "no-such-schedule"


class TestMissingIdBehavior:
    """Specification of what every JSON endpoint does with an id that does
    not exist. The rule is uniform: "does not exist" is 404 everywhere, and
    400 is reserved for malformed input (see TestMalformedInput)."""

    # (method, url template, expected status, note)
    CASES: tuple[tuple[str, str, int, str], ...] = (
        ("GET", "/api/jobs/{id}", 404, "ok"),
        ("GET", "/api/jobs/{id}/history", 404, "ok"),
        ("GET", "/api/jobs/{id}/steps", 404, "ok"),
        ("DELETE", "/api/jobs/{id}", 404, "ok"),
        # Mutations agree with the reads: a missing job is 404, not 400.
        ("POST", "/api/jobs/{id}/retry", 404, "ok"),
        ("POST", "/api/jobs/{id}/cancel", 404, "ok"),
        ("POST", "/api/dead-letters/{id}/retry", 404, "ok"),
        ("GET", "/api/schedules/{name}", 404, "ok"),
        # The schedule verbs raise ScheduleNotFound, registered as the 404:
        # the same answer as the sibling GET.
        ("POST", "/api/schedules/{name}/enable", 404, "ok"),
        ("POST", "/api/schedules/{name}/disable", 404, "ok"),
        ("DELETE", "/api/schedules/{name}", 404, "ok"),
        # Deliberate exception: an unknown schedule's log is empty, not an
        # error (documented in api_schedule_history).
        ("GET", "/api/schedules/{name}/history", 200, "200 with []"),
    )

    @pytest.mark.asyncio
    async def test_missing_ids_return_documented_statuses(self, web: Harness):
        actual: list[tuple[str, str, int]] = []
        for method, template, _expected, _note in self.CASES:
            url = template.format(id=MISSING_ID, name=MISSING_SCHEDULE)
            resp = web.client.request(method, url)
            actual.append((method, template, resp.status))

        expected = [(m, t, s) for m, t, s, _ in self.CASES]
        assert actual == expected

    @pytest.mark.asyncio
    async def test_missing_id_404s_carry_a_json_error_body(self, web: Harness):
        """A 404 is not an empty error page: it names the row."""
        for method, template, expected, _note in self.CASES:
            if expected != 404:
                continue
            url = template.format(id=MISSING_ID, name=MISSING_SCHEDULE)
            resp = web.client.request(method, url)
            assert resp.headers["content-type"].startswith("application/json"), url
            body = resp.json()
            missing = MISSING_SCHEDULE if "/schedules/" in template else str(MISSING_ID)
            assert missing in body["detail"], (url, body)

    @pytest.mark.asyncio
    async def test_missing_schedule_history_is_empty_list(self, web: Harness):
        resp = web.client.get(f"/api/schedules/{MISSING_SCHEDULE}/history")
        assert resp.status == 200
        assert resp.json() == []

    @pytest.mark.asyncio
    async def test_unknown_queue_stats_is_empty_list(self, web: Harness):
        """A queue that was never used is not an error: empty stats, 200."""
        resp = web.client.get("/api/queues/no_such_queue_ever/stats")
        assert resp.status == 200
        assert resp.json() == []

    @pytest.mark.asyncio
    async def test_pause_creates_control_row_for_unknown_queue(
        self, web: Harness, db_pool: Database, test_id: str
    ):
        """A mutation against a queue that does not exist *creates* it. Kept
        deliberately: queues are implicit, and pre-emptively pausing one before
        its first job is a legitimate operation (documented in the handler)."""
        queue = f"ghost_{test_id}"
        resp = web.client.post(f"/api/queues/{queue}/pause")
        assert resp.status == 200
        assert (resp.json())["paused"] is True

        conn = db_pool
        assert (
            await conn.query_val("SELECT paused FROM jorb_queue WHERE name = $1", queue)
            is True
        )

    @pytest.mark.asyncio
    async def test_queue_name_length_is_bounded_on_every_queue_route(
        self, web: Harness, db_pool: Database
    ):
        """Pre-emptive pause is allowed, so the row a caller can insert is
        bounded instead: a name over MAX_QUEUE_NAME_LENGTH is 400 on
        every queue route and writes nothing."""
        long_name = "q" * (MAX_QUEUE_NAME_LENGTH + 1)
        at_limit = f"{'q' * (MAX_QUEUE_NAME_LENGTH - 9)}{uuid.uuid4().hex[:9]}"

        for method, url in (
            ("POST", f"/api/queues/{long_name}/pause"),
            ("POST", f"/api/queues/{long_name}/resume"),
            ("GET", f"/api/queues/{long_name}/stats"),
        ):
            resp = web.client.request(method, url)
            assert resp.status == 400, url
            assert "queue name" in (resp.json())["detail"]

        conn = db_pool
        assert (
            await conn.query_val(
                "SELECT COUNT(*) FROM jorb_queue WHERE length(name) > $1",
                MAX_QUEUE_NAME_LENGTH,
            )
            == 0
        )

        # Exactly at the bound still works: the limit is not a moved goalpost.
        resp = web.client.post(f"/api/queues/{at_limit}/pause")
        assert resp.status == 200

    @pytest.mark.asyncio
    async def test_failed_mutations_have_no_side_effects(
        self, web: Harness, db_pool: Database
    ):
        """A retry/cancel/delete against a missing id must not create rows."""
        conn = db_pool
        before_jobs = await conn.query_val("SELECT COUNT(*) FROM jorb")
        before_scheds = await conn.query_val("SELECT COUNT(*) FROM jorb_schedule")

        for method, url in (
            ("POST", f"/api/jobs/{MISSING_ID}/retry"),
            ("POST", f"/api/jobs/{MISSING_ID}/cancel"),
            ("DELETE", f"/api/jobs/{MISSING_ID}"),
            ("POST", f"/api/dead-letters/{MISSING_ID}/retry"),
            ("DELETE", f"/api/schedules/{MISSING_SCHEDULE}"),
        ):
            resp = web.client.request(method, url)
            assert resp.status == 404, f"{method} {url} -> {resp.status}"

        conn = db_pool
        assert await conn.query_val("SELECT COUNT(*) FROM jorb") == before_jobs
        assert (
            await conn.query_val("SELECT COUNT(*) FROM jorb_schedule") == before_scheds
        )


class TestRefusedMutations:
    """The OTHER half of TestMissingIdBehavior: the job exists, and the verb
    refuses it anyway.

    Every mutation verb refuses with OperatingRefused (registered as the 400)
    naming the state the job is in. Without these, a verb that answered a
    refusal as a value would return 2xx with a refusal body for a mutation that changed
    nothing, and every caller that checks the HTTP code (curl, htmx, a deploy
    script) would read "done".

    The refusal message is also asserted NOT to quote a pre-read state: the
    row is read before the verb runs, so a concurrent operator made the
    message contradict itself. The returned status is the authority.
    """

    @staticmethod
    async def _job(pool: Database, queue: str, state: str) -> int:
        job_id: int = await pool.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue, priority, state)
               VALUES ('pyjobby_tests.dxe_jobs.OkJob', '{}', $1, 100, $2)
               RETURNING id""",
            queue,
            state,
        )
        return job_id

    @pytest.mark.asyncio
    async def test_retry_of_a_running_job_is_400(
        self, web: Harness, db_pool: Database, unique_queue: str
    ):
        """Retry takes dead-lettered/cancelled only. A running job is refused --
        a 200 would tell the operator their retry landed while the original
        attempt is still executing -- naming the state the job is in after
        the statement declined (read in its transaction, never a snapshot
        from before the verb)."""
        job_id = await self._job(db_pool, unique_queue, "running")

        resp = web.client.post(f"/api/jobs/{job_id}/retry")

        assert resp.status == 400
        body = resp.json()
        assert str(job_id) in body["detail"]
        assert f"Job {job_id} is running" in body["detail"]
        assert "dead_lettered or cancelled" in body["detail"]
        # and the refusal changed nothing
        assert (
            await db_pool.query_val("SELECT state FROM jorb WHERE id = $1", job_id)
            == "running"
        )

    @pytest.mark.asyncio
    async def test_cancel_of_a_finished_job_is_400(
        self, web: Harness, db_pool: Database, unique_queue: str
    ):
        """Terminal is terminal: there is nothing left to cancel."""
        job_id = await self._job(db_pool, unique_queue, "finished")

        resp = web.client.post(f"/api/jobs/{job_id}/cancel")

        assert resp.status == 400
        body = resp.json()
        assert str(job_id) in body["detail"]
        assert f"Job {job_id} is finished" in body["detail"]
        assert (
            await db_pool.query_val("SELECT state FROM jorb WHERE id = $1", job_id)
            == "finished"
        )

    @pytest.mark.asyncio
    async def test_dead_letters_retry_of_a_non_crashed_job_is_400(
        self, web: Harness, db_pool: Database, unique_queue: str
    ):
        """The dead letters is the dead-lettered jobs by definition, so the dead-letter retry has a
        narrower guard than the ordinary one: a queued job is not in it."""
        job_id = await self._job(db_pool, unique_queue, "queued")

        resp = web.client.post(f"/api/dead-letters/{job_id}/retry")

        assert resp.status == 400
        body = resp.json()
        assert str(job_id) in body["detail"]
        assert f"Job {job_id} is queued: only a dead_lettered job" in body["detail"]
        assert (
            await db_pool.query_val("SELECT state FROM jorb WHERE id = $1", job_id)
            == "queued"
        )

    @pytest.mark.asyncio
    async def test_html_dead_letters_retry_of_a_non_crashed_job_is_400(
        self, web: Harness, db_pool: Database, unique_queue: str
    ):
        """The htmx button takes the same refusal: ?format=html must not swap
        a refreshed table in as though the retry had happened."""
        job_id = await self._job(db_pool, unique_queue, "cancelled")

        resp = web.client.post(f"/api/dead-letters/{job_id}/retry?format=html")

        assert resp.status == 400
        assert resp.headers["content-type"].startswith("application/json")


class TestMalformedInput:
    """Path ids are the router's ``{id:int}`` grammar and query strings are
    declared models, so malformed input never reaches ``int()`` or
    PostgreSQL. A path segment that is not an integer names no route (the
    unified 404, the platform's rule for every typed path parameter); an
    integer outside the key column's range, and a malformed query parameter,
    are the unified 400 with ``errors`` naming the parameter. Nothing
    is silently clamped — a clamped limit/offset would return the wrong page
    of results while claiming success."""

    NON_INTEGER_PATHS: tuple[tuple[str, str, int], ...] = (
        ("GET", "/api/jobs/abc", 404),
        ("GET", "/api/jobs/1.5", 404),
        # An integer, but no row id: refused by the key column's range.
        ("GET", "/api/jobs/-1", 400),
        ("GET", "/api/jobs/1_0", 404),
        # Past i64: not an integer the grammar reads.
        ("GET", "/api/jobs/9223372036854775808", 404),
        ("GET", "/api/jobs/abc/history", 404),
        ("GET", "/api/jobs/abc/steps", 404),
        ("POST", "/api/jobs/abc/retry", 404),
        ("POST", "/api/jobs/abc/cancel", 404),
        ("DELETE", "/api/jobs/abc", 404),
        ("POST", "/api/dead-letters/abc/retry", 404),
    )

    @pytest.mark.asyncio
    async def test_non_integer_path_ids(self, web: Harness):
        """A path id that is not a decimal integer names no route (404); an
        integer that is no row id (negative) is a 400 -- on every per-id
        route."""
        actual = []
        for method, url, _expected in self.NON_INTEGER_PATHS:
            resp = web.client.request(method, url)
            actual.append((method, url, resp.status))
        assert actual == list(self.NON_INTEGER_PATHS)

    @pytest.mark.asyncio
    async def test_schedule_name_length_is_bounded_on_every_schedule_route(
        self, web: Harness
    ):
        """A schedule's path segment is its NAME, so the bound is the name's:
        one longer than MAX_SCHEDULE_NAME_LENGTH (the form's own limit) is the
        unified 400 naming ``name`` on every per-schedule route, before a
        query; one at the bound is an ordinary lookup."""
        long_name = "s" * (MAX_SCHEDULE_NAME_LENGTH + 1)
        for method, url in (
            ("GET", f"/api/schedules/{long_name}"),
            ("POST", f"/api/schedules/{long_name}/enable"),
            ("POST", f"/api/schedules/{long_name}/disable"),
            ("DELETE", f"/api/schedules/{long_name}"),
            ("GET", f"/api/schedules/{long_name}/history"),
        ):
            body = web.client.request(method, url).json()
            assert body["status"] == 400, (method, url, body)
            assert "name" in body["errors"], (method, url, body)
        at_limit = "s" * MAX_SCHEDULE_NAME_LENGTH
        assert web.client.get(f"/api/schedules/{at_limit}").status == 404

    @pytest.mark.asyncio
    async def test_out_of_range_path_id_says_which_id(self, web: Harness):
        body = web.client.get("/api/jobs/-1/history").json()
        assert body["status"] == 400
        assert "job_id" in body["errors"]
        assert "job_id" in body["detail"]

    QUERY_CASES: tuple[tuple[str, int, str], ...] = (
        # Non-integers are rejected by the parser, not by int().
        ("/api/jobs?limit=abc", 400, "not an integer"),
        ("/api/jobs?offset=abc", 400, "not an integer"),
        ("/api/dead-letters?limit=abc", 400, "not an integer"),
        ("/api/stats?since_hours=abc", 400, "not an integer"),
        (f"/api/schedules/{MISSING_SCHEDULE}/history?limit=abc", 400, "not an integer"),
        # Negative LIMIT/OFFSET never reaches PostgreSQL.
        ("/api/jobs?limit=-1", 400, "below minimum"),
        ("/api/jobs?offset=-1", 400, "below minimum"),
        ("/api/dead-letters?limit=-1", 400, "below minimum"),
        # Absurd values are refused instead of overflowing the bigint bind or
        # the datetime arithmetic.
        ("/api/jobs?limit=99999999999999999999", 400, "above int64"),
        ("/api/stats?since_hours=999999999999", 400, "above MAX_SINCE_HOURS"),
        # A page is bounded on every listing route, not just the busy one.
        (f"/api/jobs?limit={max_limit() + 1}", 400, "above REQUEST_MAX_LIMIT"),
        (f"/api/dead-letters?limit={max_limit() + 1}", 400, "above REQUEST_MAX_LIMIT"),
        (
            f"/api/schedules/{MISSING_SCHEDULE}/history?limit={max_limit() + 1}",
            400,
            "above REQUEST_MAX_LIMIT",
        ),
        (f"/api/jobs/{MISSING_ID}/history?limit={max_limit() + 1}", 400, "ditto"),
        (f"/api/jobs/{MISSING_ID}/steps?limit={max_limit() + 1}", 400, "ditto"),
        (f"/api/stats?since_hours={MAX_SINCE_HOURS + 1}", 400, "wider than 90 days"),
        # Invalid enum is checked against db.JobState before the query runs.
        ("/api/jobs?state=not_a_state", 400, "invalid state"),
        # Benign cases that DO work, unchanged:
        ("/api/jobs?limit=0", 400, "a page of nothing is not a page"),
        (f"/api/jobs?offset={max_offset() + 1}", 400, "above REQUEST_MAX_OFFSET"),
        (f"/api/jobs?limit={max_limit()}", 200, "the bound itself is a page"),
        ("/api/jobs?limit=", 200, "empty value -> default"),
        ("/api/stats?since_hours=0", 200, "no window"),
        (f"/api/stats?since_hours={MAX_SINCE_HOURS}", 200, "widest window"),
        ("/api/jobs?state=dead_lettered", 200, "valid state"),
        ("/api/jobs?format=bogus", 400, "a format is json or html"),
        # A bool is read by conf.parse_bool: an unknown spelling is a 400
        # naming the field, never read as False.
        ("/api/schedules?enabled=maybe", 400, "unparsable bool refused"),
        ("/api/schedules?enabled=flase", 400, "a typo is not false"),
        ("/api/schedules?enabled=yes", 200, "a known spelling"),
        ("/api/schedules?enabled=off", 200, "a known spelling"),
    )

    @pytest.mark.asyncio
    async def test_malformed_query_parameters(self, web: Harness):
        actual = []
        for url, _expected, _note in self.QUERY_CASES:
            resp = web.client.get(url)
            actual.append((url, resp.status))
        assert actual == [(u, s) for u, s, _ in self.QUERY_CASES]

    @pytest.mark.asyncio
    async def test_rejected_query_parameters_name_themselves(self, web: Harness):
        """The 400 body is useful: ``errors`` names the parameter, and the
        message says what it must be."""
        body = web.client.get("/api/jobs?limit=abc").json()
        assert set(body["errors"]) == {"limit"}, body

        body = web.client.get("/api/jobs?offset=-1").json()
        assert set(body["errors"]) == {"offset"}, body

        body = web.client.get("/api/jobs?state=not_a_state").json()
        assert set(body["errors"]) == {"state"}, body

        assert "dead_lettered" in str(
            body["errors"]["state"]
        )  # the valid set is spelled out

        body = web.client.get("/api/schedules?enabled=flase").json()
        assert set(body["errors"]) == {"enabled"}, body

    @pytest.mark.asyncio
    async def test_out_of_range_values_never_reach_postgresql(
        self, web: Harness, db_pool: Database, unique_queue: str
    ):
        """A rejected request runs no query at all, so a hostile limit cannot
        be used to make PostgreSQL do work."""
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('RangeJob', '{}', $1, 100, 'queued')
            """,
            unique_queue,
        )
        for url in (
            "/api/jobs?limit=-1",
            "/api/jobs?limit=99999999999999999999",
            "/api/stats?since_hours=999999999999",
            "/api/jobs?state=not_a_state",
        ):
            resp = web.client.get(url)
            assert resp.status == 400, url
            assert (resp.json())["detail"], url

        # The pool is untouched and the next real request still works.
        resp = web.client.get(f"/api/jobs?queue={unique_queue}")
        assert resp.status == 200
        assert len(resp.json()) == 1

    @pytest.mark.asyncio
    async def test_limit_zero_is_refused(
        self, web: Harness, db_pool: Database, unique_queue: str
    ):
        """limit=0 is refused like every listing's (1..REQUEST_MAX_LIMIT): a
        page of nothing is not a page, and it used to answer an empty list
        here while other routes read it as the default page."""
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('LimitJob', '{}', $1, 100, 'queued')
            """,
            unique_queue,
        )
        assert web.client.get("/api/jobs?limit=0").status == 400
        full = web.client.get(f"/api/jobs?queue={unique_queue}").json()
        assert len(full) == 1

    @pytest.mark.asyncio
    async def test_huge_offset_is_empty_not_an_error(self, web: Harness):
        resp = web.client.get("/api/jobs?offset=1000000")
        assert resp.status == 200
        assert resp.json() == []

    @pytest.mark.asyncio
    async def test_schedule_create_missing_required_field(self, web: Harness):
        """A form without a required field is a 400 whose ``errors`` names
        the field (the typed body's refusal, before the handler runs), not a
        KeyError escaping as a 500."""
        resp = web.client.post(
            "/api/schedules",
            data={"job_name": "app.jobs.NoName", "cron": "0 * * * *"},
        )
        assert resp.status == 400
        assert set((resp.json())["errors"]) == {"name"}

        resp = web.client.post("/api/schedules", data={})
        assert resp.status == 400
        # The target is job_name OR dag_name and the timing cron OR
        # every_seconds, so none of those is required by itself: the typed
        # body names the one that is, and a form that gets past it with no
        # target (or no timing) is refused naming both fields of the pair
        # (test_web_admin.TestScheduleCreateForm).
        assert set((resp.json())["errors"]) == {"name"}
        resp = web.client.post(
            "/api/schedules", data={"name": "untargeted", "cron": "0 * * * *"}
        )
        assert resp.status == 400
        assert set((resp.json())["errors"]) == {"job_name", "dag_name"}
        resp = web.client.post(
            "/api/schedules", data={"name": "untimed", "job_name": "app.jobs.NoName"}
        )
        assert resp.status == 400
        assert set((resp.json())["errors"]) == {"cron", "every_seconds"}

        # A present-but-empty field is as useless as an absent one.
        resp = web.client.post(
            "/api/schedules",
            data={"name": "", "job_name": "app.jobs.NoName", "cron": "0 * * * *"},
        )
        assert resp.status == 400
        assert set((resp.json())["errors"]) == {"name"}

    @pytest.mark.asyncio
    async def test_schedule_create_non_integer_prio_is_400(self, web: Harness):
        """A priority that is not an integer is the typed body's 400, naming
        the field."""
        resp = web.client.post(
            "/api/schedules",
            data={
                "name": f"badprio_{uuid.uuid4().hex[:8]}",
                "job_name": "app.jobs.BadPrio",
                "cron": "0 * * * *",
                "priority": "high",
            },
        )
        assert resp.status == 400
        assert set((resp.json())["errors"]) == {"priority"}

    @pytest.mark.asyncio
    async def test_schedule_create_overlong_description_is_400_and_writes_no_row(
        self, web: Harness, db_pool: Database
    ):
        """The description is stored and rendered in every listing: one past
        its bound is the typed body's 400 naming it, and no row."""
        name = f"longdesc_{uuid.uuid4().hex[:8]}"
        resp = web.client.post(
            "/api/schedules",
            data={
                "name": name,
                "job_name": "app.jobs.LongDesc",
                "cron": "0 * * * *",
                "description": "d" * (MAX_SCHEDULE_DESCRIPTION_LENGTH + 1),
            },
        )
        assert resp.status == 400
        assert set((resp.json())["errors"]) == {"description"}
        assert (
            await db_pool.query_val(
                "SELECT COUNT(*) FROM jorb_schedule WHERE name = $1", name
            )
            == 0
        )

    @pytest.mark.asyncio
    async def test_schedule_create_above_prio_ceiling_is_400_and_writes_no_row(
        self, web: Harness, db_pool: Database
    ):
        """A well-formed integer is not a claimable one. Above the worker
        ceiling every firing of this schedule would mint a job that sits
        `queued` forever, so the row must not be created at all."""
        name = f"overprio_{uuid.uuid4().hex[:8]}"
        resp = web.client.post(
            "/api/schedules",
            data={
                "name": name,
                "job_name": "app.jobs.OverPrio",
                "cron": "0 * * * *",
                "priority": str(DEFAULT_PRIORITY_CEILING + 1),
            },
        )
        assert resp.status == 400
        error = (resp.json())["detail"]
        assert (
            f"priority {DEFAULT_PRIORITY_CEILING + 1} is above the worker "
            f"priority ceiling ({DEFAULT_PRIORITY_CEILING})" in error
        )
        assert "LOWER numbers are MORE urgent" in error

        conn = db_pool
        assert (
            await conn.query_val(
                "SELECT COUNT(*) FROM jorb_schedule WHERE name = $1", name
            )
            == 0
        )

    @pytest.mark.asyncio
    async def test_schedule_create_at_prio_ceiling_is_accepted(
        self, web: Harness, db_pool: Database
    ):
        """The mirror: the ceiling itself is claimable, so it goes through."""
        name = f"atprio_{uuid.uuid4().hex[:8]}"
        resp = web.client.post(
            "/api/schedules",
            data={
                "name": name,
                "job_name": "app.jobs.AtPrio",
                "cron": "0 * * * *",
                "priority": str(DEFAULT_PRIORITY_CEILING),
            },
        )
        assert resp.status == 201

        conn = db_pool
        assert (
            await conn.query_val(
                "SELECT priority FROM jorb_schedule WHERE name = $1", name
            )
            == DEFAULT_PRIORITY_CEILING
        )

    @pytest.mark.asyncio
    async def test_schedule_ceiling_is_the_one_this_front_was_told(
        self, web: Harness, db_pool: Database
    ):
        """`FrontSettings(priority_ceiling=N)` (jobs.toml's `priority_ceiling`) is
        this surface's version of `JobClient(database, priority_ceiling=N)`: a
        fleet running `hyper jobs worker --priority-ceiling 5000` declares it once and the
        dashboard's limit moves with it."""
        declared = web.front.with_settings(FrontSettings(priority_ceiling=5000))
        client = await declared.client(Role.OPERATOR)

        name = f"declared_{uuid.uuid4().hex[:8]}"
        ok = client.post(
            "/api/schedules",
            data={
                "name": name,
                "job_name": "app.jobs.Declared",
                "cron": "0 * * * *",
                "priority": "5000",
            },
        )
        assert ok.status == 201

        refused_name = f"{name}_2"
        refused = client.post(
            "/api/schedules",
            data={
                "name": refused_name,
                "job_name": "app.jobs.Declared",
                "cron": "0 * * * *",
                "priority": "5001",
            },
        )
        assert refused.status == 400
        assert (
            "priority 5001 is above the worker priority ceiling (5000)"
            in (refused.json())["detail"]
        )

        conn = db_pool
        assert (
            await conn.query_val(
                "SELECT priority FROM jorb_schedule WHERE name = $1", name
            )
            == 5000
        )
        assert (
            await conn.query_val(
                "SELECT COUNT(*) FROM jorb_schedule WHERE name = $1", refused_name
            )
            == 0
        )

    @pytest.mark.asyncio
    async def test_schedule_form_states_the_ceiling_and_the_ordering(
        self, web: Harness
    ):
        """The form says which way the numbers run, because the inverted
        ordering is what produces the unclaimable value in the first place."""
        resp = web.client.get("/schedules")
        assert resp.status == 200
        body = resp.text()

        assert f'name="priority" value="100" max="{DEFAULT_PRIORITY_CEILING}"' in body
        assert (
            f"LOWER is MORE urgent. Above the worker priority ceiling "
            f"({DEFAULT_PRIORITY_CEILING}) no worker ever claims the job." in body
        )
        assert "<!--PRIO_FIELD-->" not in body

    @pytest.mark.asyncio
    async def test_schedule_create_invalid_cron_is_400(self, web: Harness):
        """The one validated field: croniter's failure becomes a clean 400."""
        resp = web.client.post(
            "/api/schedules",
            data={
                "name": f"badcron_{uuid.uuid4().hex[:8]}",
                "job_name": "app.jobs.BadCron",
                "cron": "not a cron",
            },
        )
        assert resp.status == 400
        assert "malformed cron expression" in (resp.json())["detail"]

    @pytest.mark.asyncio
    async def test_duplicate_schedule_name_is_409(
        self, web: Harness, db_pool: Database
    ):
        """The UNIQUE(name) violation is a conflict, not a server error."""
        name = f"dupe_{uuid.uuid4().hex[:8]}"
        form: dict[str, Any] = {
            "name": name,
            "job_name": "app.jobs.Dupe",
            "cron": "0 * * * *",
        }
        first = web.client.post("/api/schedules", data=form)
        assert first.status == 201
        second = web.client.post("/api/schedules", data=form)
        assert second.status == 409
        assert name in (second.json())["detail"]

        # And the conflict left exactly one row behind.
        conn = db_pool
        assert (
            await conn.query_val(
                "SELECT COUNT(*) FROM jorb_schedule WHERE name = $1", name
            )
            == 1
        )

    @pytest.mark.asyncio
    async def test_unknown_route_is_404_and_bad_method_is_405(self, web: Harness):
        """Routing itself is sane: no stack traces for the obvious probes."""
        resp = web.client.get("/../../etc/passwd")
        assert resp.status == 404

        # A method no route registered for a path some other method serves is
        # the platform router's 405, naming the methods that do.
        resp = web.client.post("/api/workers")
        assert resp.status == 405
        allow = {k.lower(): v for k, v in resp.headers.items()}["allow"]
        assert "GET" in allow.split(", ") and "POST" not in allow.split(", ")


# =============================================================================
# 6. Cross-site mutation defense
# =============================================================================


class TestCrossSiteMutations:
    """A signed-in operator's browser carries the session cookie to any page
    that posts to the front, so every mutation is CSRF-checked: the web
    stack's double-submit token, which the admin's own pages send (base.html
    puts it on every htmx request) and a cross-site page cannot read. These
    pin both halves: the forged request is refused and writes nothing, and
    the front's own page's request goes through. (Scripting is a signed-in
    client like any other: it echoes the token its sign-in was issued.)"""

    # One mutation of each shape the router exposes.
    MUTATIONS: tuple[tuple[str, str], ...] = (
        ("POST", f"/api/jobs/{MISSING_ID}/retry"),
        ("POST", f"/api/jobs/{MISSING_ID}/cancel"),
        ("DELETE", f"/api/jobs/{MISSING_ID}"),
        ("POST", "/api/queues/csrf-probe/pause"),
        ("POST", "/api/schedules"),
        ("DELETE", f"/api/schedules/{MISSING_SCHEDULE}"),
        ("POST", f"/api/dead-letters/{MISSING_ID}/retry"),
    )

    @pytest.mark.asyncio
    async def test_cross_site_mutations_are_403(self, web: Harness):
        """The session cookie without the token: every mutating route refuses
        it before its handler runs."""
        forged = web.front.forged_headers(web.client)
        actual = []
        for method, url in self.MUTATIONS:
            resp = web.front.anonymous().request(method, url, headers=forged)
            actual.append((method, url, resp.status))
        assert actual == [(m, u, 403) for m, u in self.MUTATIONS]

    @pytest.mark.asyncio
    async def test_a_wrong_token_is_403(self, web: Harness):
        """A token the browser was not issued is no token."""
        resp = web.front.anonymous().post(
            "/api/queues/csrf-probe/pause",
            headers={
                **web.front.forged_headers(web.client),
                get_setting("CSRF_HEADER_NAME"): "0" * 32,
            },
        )
        assert resp.status == 403

    @pytest.mark.asyncio
    async def test_the_403_says_why(self, web: Harness):
        resp = web.front.anonymous().post(
            "/api/queues/csrf-probe/pause",
            headers=web.front.forged_headers(web.client),
        )
        assert resp.status == 403
        assert "CSRF" in (resp.json())["detail"]

    @pytest.mark.asyncio
    async def test_cross_site_mutation_has_no_side_effect(
        self, web: Harness, db_pool: Database, unique_queue: str
    ):
        """The point of the refusal: the write does not happen. The attacker
        never sees the response either way, so only the row matters."""
        resp = web.front.anonymous().post(
            f"/api/queues/{unique_queue}/pause",
            headers=web.front.forged_headers(web.client),
        )
        assert resp.status == 403

        assert (
            await db_pool.query_val(
                "SELECT COUNT(*) FROM jorb_queue WHERE name = $1", unique_queue
            )
            == 0
        )

    @pytest.mark.asyncio
    async def test_same_origin_mutations_are_allowed(
        self, web: Harness, db_pool: Database, unique_queue: str
    ):
        """The admin's own htmx buttons: the token the page was served with.
        This is the case the check must never break."""
        resp = web.client.post(f"/api/queues/{unique_queue}/pause")
        assert resp.status == 200

        assert (
            await db_pool.query_val(
                "SELECT paused FROM jorb_queue WHERE name = $1", unique_queue
            )
            is True
        )

    @pytest.mark.asyncio
    async def test_the_pages_carry_the_token_htmx_sends(self, web: Harness):
        """Every page puts the token on the body as an htmx header, so every
        hx-post and hx-delete its fragments swap in sends it."""
        token = web.client.cookie(get_setting("CSRF_COOKIE_NAME"))
        assert token
        header = get_setting("CSRF_HEADER_NAME")
        for path in STATIC_HTML_PAGES:
            body = web.client.get(path).text()
            assert f'hx-headers=\'{{"{header}": "{token}"}}\'' in body, path

    @pytest.mark.asyncio
    async def test_reads_are_never_blocked(self, web: Harness):
        """GET is not CSRF-checked: it changes nothing, and the same-origin
        policy already stops a cross-site page from reading the response."""
        forged = web.front.forged_headers(web.client)
        for url in ("/", "/api/jobs", "/api/queues"):
            resp = web.front.anonymous().get(url, headers=forged)
            assert resp.status == 200, url

    @pytest.mark.asyncio
    async def test_cross_site_form_post_shape_is_refused(
        self, web: Harness, db_pool: Database
    ):
        """The real attack, verbatim: a form-encoded POST with the headers a
        browser attaches to a cross-site form submission, and the cookies."""
        name = f"csrf_{uuid.uuid4().hex[:8]}"
        resp = web.front.anonymous().post(
            "/api/schedules",
            data={
                "name": name,
                "job_name": "app.jobs.Csrf",
                "cron": "0 * * * *",
            },
            headers={
                **web.front.forged_headers(web.client),
                "Sec-Fetch-Site": "cross-site",
                "Sec-Fetch-Mode": "navigate",
                "Origin": "http://evil.example.com",
            },
        )
        assert resp.status == 403
        assert (
            await db_pool.query_val(
                "SELECT COUNT(*) FROM jorb_schedule WHERE name = $1", name
            )
            == 0
        )


# =============================================================================
# 7. job_name shape at the API door
# =============================================================================


class TestJobNameShape:
    """`jorb_schedule.job_name` is the input to an import on every worker:
    the module named by everything before the last dot is imported, and its
    module-level code runs before anything checks that the result is a Job.
    An operator's HTTP request writes that column, so the door checks that
    the value is at least SHAPED like an import path.

    This bounds the shape only -- resolving an arbitrary dotted path is the
    deliberate feature, and whoever can create a schedule can still name any
    class importable on the workers' path. That is the documented trust model
    (docs/ADMIN_TOOLS.md); the surface must not be exposed to an untrusted
    network."""

    REFUSED: tuple[tuple[str, str], ...] = (
        ("nodots", "a bare name names no module"),
        ("a..b", "empty segment"),
        (".leading.Dot", "leading dot"),
        ("trailing.dot.", "trailing dot"),
        (" x.y", "leading whitespace"),
        ("x.y ", "trailing whitespace"),
        ("mod ule.Class", "interior whitespace"),
        ("mod-ule.Class", "not an identifier"),
        ("os.path/../etc/passwd", "a filesystem path is not an import path"),
        ("http://evil.example.com/x.py", "nor is a URL"),
        ("1mod.Class", "identifiers do not start with a digit"),
        ("mod.Class;rm -rf /", "nor is a shell command"),
        ("a." + "b" * 300, "longer than the 255-character cap"),
    )

    @pytest.mark.asyncio
    async def test_misshapen_job_name_is_400(self, web: Harness):
        actual = []
        for job_name, _why in self.REFUSED:
            resp = web.client.post(
                "/api/schedules",
                data={
                    "name": f"shape_{uuid.uuid4().hex[:8]}",
                    "job_name": job_name,
                    "cron": "0 * * * *",
                },
            )
            actual.append((job_name, resp.status))
        assert actual == [(jc, 400) for jc, _ in self.REFUSED]

    @pytest.mark.asyncio
    async def test_empty_job_name_is_the_missing_field_400(self, web: Harness):
        """An empty string never reaches the validator: it names no target,
        refused naming both target fields (job_name or dag_name). Still a
        400, still no row."""
        resp = web.client.post(
            "/api/schedules",
            data={
                "name": f"shape_{uuid.uuid4().hex[:8]}",
                "job_name": "",
                "cron": "0 * * * *",
            },
        )
        assert resp.status == 400
        assert set((resp.json())["errors"]) == {"job_name", "dag_name"}

    @pytest.mark.asyncio
    async def test_the_400_says_what_a_job_name_looks_like(self, web: Harness):
        resp = web.client.post(
            "/api/schedules",
            data={
                "name": f"shape_{uuid.uuid4().hex[:8]}",
                "job_name": "nodots",
                "cron": "0 * * * *",
            },
        )
        assert resp.status == 400
        error = (resp.json())["detail"]
        assert "invalid job_name 'nodots'" in error
        assert "myapp.jobs.SendEmail" in error

    @pytest.mark.asyncio
    async def test_refused_job_name_writes_no_row(
        self, web: Harness, db_pool: Database
    ):
        name = f"shape_{uuid.uuid4().hex[:8]}"
        resp = web.client.post(
            "/api/schedules",
            data={"name": name, "job_name": "nodots", "cron": "0 * * * *"},
        )
        assert resp.status == 400

        conn = db_pool
        assert (
            await conn.query_val(
                "SELECT COUNT(*) FROM jorb_schedule WHERE name = $1", name
            )
            == 0
        )

    @pytest.mark.asyncio
    async def test_a_real_dotted_path_still_works(
        self, web: Harness, db_pool: Database
    ):
        """The feature the check must not break: any importable dotted path,
        with no allowlist of modules anywhere."""
        name = f"shape_{uuid.uuid4().hex[:8]}"
        resp = web.client.post(
            "/api/schedules",
            data={
                "name": name,
                "job_name": "pyjobby_tests.dxe_jobs.OkJob",
                "cron": "0 * * * *",
            },
        )
        assert resp.status == 201

        conn = db_pool
        assert (
            await conn.query_val(
                "SELECT job_name FROM jorb_schedule WHERE name = $1", name
            )
            == "pyjobby_tests.dxe_jobs.OkJob"
        )


# =============================================================================
# 8. Bounded pages and bounded windows
# =============================================================================


class TestBoundedResponses:
    """Every listing route caps its page and the metrics window caps its
    span, because both are a single request asking this process to do
    unbounded work: REQUEST_MAX_LIMIT rows must be materialized, shipped and
    (for format=html) concatenated into one string, and a metrics window is
    index-backed only while it is narrow."""

    @pytest.mark.asyncio
    async def test_over_limit_names_the_bound(self, web: Harness):
        """Refused, not clamped -- a silently clamped limit returns the wrong
        page while claiming success (see TestMalformedInput)."""
        resp = web.client.get(f"/api/jobs?limit={max_limit() + 1}")
        assert resp.status == 400
        body = resp.json()
        assert set(body["errors"]) == {"limit"}, body
        assert "REQUEST_MAX_LIMIT" in str(body["errors"]["limit"]), body

    @pytest.mark.asyncio
    async def test_the_metrics_window_is_days_not_centuries(self, web: Harness):
        """A century-wide window makes /api/stats read the whole jorb
        table; 90 days is wider than any retention policy here."""
        assert MAX_SINCE_HOURS == 24 * 90

        resp = web.client.get(f"/api/stats?since_hours={MAX_SINCE_HOURS + 1}")
        assert resp.status == 400
        assert set((resp.json())["errors"]) == {"since_hours"}

    @pytest.mark.asyncio
    async def test_per_job_trails_are_paged(
        self, web: Harness, db_pool: Database, unique_queue: str
    ):
        """One job's history is not a bound: a durable machine parked for a
        month writes transitions and checkpoints without limit."""
        conn = db_pool
        job_id = await conn.query_val(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('app.jobs.Trail', '{}', $1, 100, 'queued')
            RETURNING id
            """,
            unique_queue,
        )
        # The insert above already produced one trigger-written history
        # row; add enough to page.
        await conn.execute(
            """
            INSERT INTO jorb_history (job_id, event, detail)
            SELECT $1, 'queued', '{}'::jsonb FROM generate_series(1, 9)
            """,
            job_id,
        )

        resp = web.client.get(f"/api/jobs/{job_id}/history?limit=3")
        assert resp.status == 200
        assert len(resp.json()) == 3

        resp = web.client.get(f"/api/jobs/{job_id}/history")
        assert resp.status == 200
        assert len(resp.json()) == 10

        resp = web.client.get(f"/api/jobs/{job_id}/history?limit=0")
        assert resp.status == 400

    @pytest.mark.asyncio
    async def test_steps_are_paged(
        self, web: Harness, db_pool: Database, unique_queue: str
    ):
        conn = db_pool
        job_id = await conn.query_val(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('app.jobs.Steps', '{}', $1, 100, 'queued')
            RETURNING id
            """,
            unique_queue,
        )
        await conn.execute(
            """
            INSERT INTO jorb_step (job_id, step_seq, name, run_epoch, started_at)
            SELECT $1, g, 'step_' || g, 1, now() FROM generate_series(1, 5) g
            """,
            job_id,
        )

        resp = web.client.get(f"/api/jobs/{job_id}/steps?limit=2")
        assert resp.status == 200
        assert len(resp.json()) == 2

        resp = web.client.get(f"/api/jobs/{job_id}/steps")
        assert resp.status == 200
        assert len(resp.json()) == 5

    @pytest.mark.asyncio
    async def test_admin_requests_bound_how_long_a_statement_holds_a_connection(
        self, web: Harness
    ):
        """Ten slow requests must not be able to park the whole admin pool: an admin statement that cannot answer in 30 seconds is a
        bug or an attack, and either way loses its connection."""
        resp = web.client.get("/api/jobs")
        assert resp.status == 200

        # The timeout every statement on this surface actually runs under,
        # read off the server inside the request transaction every handler
        # runs in (web_admin.admin_api), not off the constant.
        async with admin_api(WebAdminSettings(), web.front.database) as api:
            in_force_ms = await api.db.query_val(
                "SELECT setting::int FROM pg_settings WHERE name = 'statement_timeout'"
            )
        assert in_force_ms == REQUEST_STATEMENT_TIMEOUT_SECONDS * 1000

    @pytest.mark.asyncio
    async def test_a_statement_past_the_request_bound_is_cancelled(
        self, web: Harness, monkeypatch: pytest.MonkeyPatch
    ):
        """The bound is enforced, not just set: a statement that outlives it
        is cancelled by the server (SQLSTATE 57014) and its request's
        transaction rolls back."""
        monkeypatch.setattr(web_admin, "REQUEST_STATEMENT_TIMEOUT_SECONDS", 0.05)
        with pytest.raises(QueryCanceled) as cancelled:
            async with admin_api(WebAdminSettings(), web.front.database) as api:
                await api.db.query_val("SELECT pg_sleep(5)")
        assert cancelled.value.sqlstate == "57014"
