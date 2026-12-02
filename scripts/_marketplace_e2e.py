"""The marketplace e2e files' shared helpers, each read strictly.

Every marketplace e2e file signs seeded accounts in, mints organization API
keys, sends them as bearer headers and checks the unified error body; the two
analytics files also wait for the rollup job to catch up. These lived as a
copy per file (``_sign_in`` in thirteen, ``_is_unified`` in eleven, a
``_json`` that read any failure as ``{}`` in all fourteen), and a copy drifts.
They live here once, reading every required response field through
``hyperdjango.testkit.reads`` so a renamed field fails where it is read.

``caught_up`` asks the rollup job's own lag (``rollups.source_lags``: each
source's oldest unfolded row) instead of re-deriving it from the cursors.
"""

import asyncio
import subprocess
import time as time_mod
import urllib.parse
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from e2e_helper import SEED_PASSWORD, E2EResponse, Session, http_get

from hyperdjango.database import Database
from hyperdjango.jobs.lifecycle import LIVE_STATES
from hyperdjango.jobs.models import JobRecord
from hyperdjango.jobs.procs import command_argv
from hyperdjango.testkit import check
from hyperdjango.testkit.determinism import wait_until
from hyperdjango.testkit.reads import JSONObject, field, objs
from services.marketplace.models import AttemptTiming
from services.marketplace.rollups import source_lags

CSRF_COOKIE = "csrftoken"
CSRF_FIELD = "_csrf_token"


def portal_form(
    s: Session, path: str, fields: dict[str, str | list[str]]
) -> E2EResponse:
    """A browser form post: urlencoded, the CSRF token as its field."""
    body = urllib.parse.urlencode(
        {**fields, CSRF_FIELD: s.cookie_jar.get(CSRF_COOKIE, "")}, doseq=True
    )
    return s.post(path, body, content_type="application/x-www-form-urlencoded")


def portal_browser(base: str, username: str, password: str = SEED_PASSWORD) -> Session:
    """A browser signed in through the platform's sign-in form."""
    s = Session(base)
    page = s.get("/login")
    check(
        f"{username}: the sign-in page renders",
        page.status == 200 and 'name="password"' in page.body,
        f"{page.status}",
    )
    r = portal_form(s, "/login", {"username": username, "password": password})
    check(
        f"{username} signs in through the form and is sent to the portal (303)",
        r.status == 303 and r.headers.get("location") == "/portal/",
        f"{r.status} {r.headers.get('location')} {r.body[:200]}",
    )
    return s


@dataclass(frozen=True, slots=True)
class MintedKey:
    """An organization API key as the mint verb answers it: the raw key
    (shown once) and its row id."""

    raw: str
    id: int


def books_ready(
    base: str,
    wanted: Callable[[list[JSONObject]], list[int] | None],
    timeout: float,
) -> list[JSONObject]:
    """The instrument listing once the book job's cold start has computed the
    books a tour reads: ``wanted`` names their ids from the listing (``None``:
    not all created yet) and each answers its public book. Right after a
    server starts the job is still deriving instruments and computing their
    first books, so a listing read at once may lack one, or list one whose
    book is still a 404 — a tour that read it at once raced the job."""
    found: list[list[JSONObject]] = []

    def ready() -> bool:
        listing = objs(http_get(f"{base}/api/public/book").expect(200), "instruments")
        ids = wanted(listing)
        if ids is None or not all(
            http_get(f"{base}/api/public/book/{i}").status == 200 for i in ids
        ):
            return False
        found.append(listing)
        return True

    wait_until(ready, timeout, desc="the book job's cold start has computed the books")
    return found[-1]


def sign_in(base: str, username: str, password: str = SEED_PASSWORD) -> Session:
    """A browser session signed in as a seeded account."""
    s = Session(base)
    s.get("/health")
    r = s.post("/api/auth/login", {"username": username, "password": password})
    check(f"{username} signs in", r.status == 200, f"{r.status} {r.body[:200]}")
    return s


def mint(s: Session, org_slug: str, name: str) -> MintedKey:
    """Mint a key for ``org_slug`` as the signed-in member: 201 with the raw
    key and its id, or an E2EContractError naming what the answer lacked."""
    body = s.post(f"/api/orgs/{org_slug}/keys", {"name": name}).expect(201)
    return MintedKey(field(body, "key", str), field(body, "id", int))


def mint_key(s: Session, org_slug: str, name: str) -> str:
    """The raw key :func:`mint` answers."""
    return mint(s, org_slug, name).raw


def bearer(key: str, app: str | None = None) -> dict[str, str]:
    """The headers that send ``key``, and the client app when one is named."""
    headers = {"Authorization": f"Bearer {key}"}
    if app is not None:
        headers["X-Client-App"] = app
    return headers


def is_unified(r: E2EResponse, status: int) -> bool:
    """Whether ``r`` is the unified error body at ``status``: the status on
    the wire, the same status in the body and a non-empty ``detail``. At
    that status the body MUST be the unified shape — a body missing either
    field raises naming it, rather than reading as "not unified"."""
    if r.status != status:
        return False
    body = r.object()
    return field(body, "status", int) == status and field(body, "detail", str) != ""


def detail(r: E2EResponse) -> str:
    """The unified error body's ``detail``, required."""
    return r.field("detail", str)


async def with_db[T](db_url: str, fn: Callable[[Database], Awaitable[T]]) -> T:
    """Run ``fn`` against a small pool of its own on ``db_url``."""
    db = Database(db_url, max_size=4)
    await db.connect()
    try:
        return await fn(db)
    finally:
        await db.disconnect()


async def caught_up(db: Database) -> bool:
    """Whether the rollup job has folded every source row written so far:
    the job's own lag names no oldest unfolded row for any source.

    Only rows already WRITTEN: attempt timings come from the served process's
    buffered writer, so a caller that expects a particular row waits for it
    first (``wait_timings``, or a read of the request's own timing row) —
    otherwise "caught up" can hold before the row exists."""
    return all(lag.oldest_unfolded is None for lag in await source_lags(db))


async def _timing_rows(db: Database) -> int:
    return await AttemptTiming.objects.using(db).count()


def wait_timings(db_url: str, expected: int, timeout_s: float) -> int:
    """The attempt fact rows written, polled until there are ``expected`` of
    them (the attempt writer flushes in the background) or ``timeout_s``."""
    deadline = time_mod.monotonic() + timeout_s
    found = asyncio.run(with_db(db_url, _timing_rows))
    while found < expected and time_mod.monotonic() < deadline:
        time_mod.sleep(0.1)
        found = asyncio.run(with_db(db_url, _timing_rows))
    return found


#: The rater's job class: the job rows the marketplace's rating queue holds.
RATE_REQUEST_JOB = "services.marketplace.app.RateRequest"


async def rating_jobs(db: Database) -> list[JobRecord]:
    """Every rating job row (the job engine's jorb) -- open or terminal."""
    return await JobRecord.objects.using(db).filter(job_name=RATE_REQUEST_JOB).all()


def open_rating_requests(jobs: list[JobRecord]) -> list[int]:
    """The request ids whose rating job has not reached a terminal state."""
    return [j.kwargs["request_id"] for j in jobs if j.state in LIVE_STATES]


def troubled_rating_jobs(jobs: list[JobRecord]) -> list[str]:
    """The rating jobs that were retried or dead-lettered, as their state
    (and attempt count) -- empty when every one ran clean."""
    return sorted(
        f"{j.state}:{j.error_count}"
        for j in jobs
        if j.state == "dead_lettered" or j.error_count > 0
    )


def disable_server_rollup(db_url: str) -> None:
    """Pause the running server's own scheduled analytics fold.

    A test that drives the rollup itself (``run_rollup`` with the config it
    states) disables the server's fold -- a schedule on its sweep queue,
    folding with the server's settings, on the scheduler's interval -- the
    way an operator disables one (`hyper jobs schedules disable`; the startup
    sync never re-enables a disabled schedule). Otherwise a tick of the
    server's can fold rows the test meant to fold and measure itself.
    """
    result = subprocess.run(
        command_argv(
            "--database", db_url, "schedules", "disable", "marketplace.analytics_rollup"
        ),
        capture_output=True,
        text=True,
        timeout=120,
    )
    check(
        "the server's scheduled rollup is disabled for the test",
        result.returncode == 0,
        result.stdout + result.stderr,
    )
