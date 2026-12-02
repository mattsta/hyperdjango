"""The complete application on ``docs/jobs.md`` runs as written.

The page's "A complete application" section is three files -- ``shop/jobs.py``,
``shop/app.py``, ``shop/seed.py`` -- each a fenced block under a
``<!-- jobs-example: shop/<file> -->`` marker. This test reads those blocks
from the page itself (never a copy), writes them as a package, imports it
against this file's database and drives what the page promises:

* the seed provisions the job engine's roles (``jobs.access.ensure_roles``);
* ``POST /orders/7/paid`` enqueues ``SendReceipt`` under its declared name on
  ``shop.receipts``, and a repeat returns the same job (the idempotency key);
* ``GET /jobs/web/send_receipt`` answers a viewer (``web_permission = VIEW``)
  and refuses an account without a jobs role;
* the declared schedule is written when the queue syncs and fires on
  ``fire_schedule``;
* a worker on the queue runs both jobs to ``finished``.

So an API change that breaks the page's example breaks here first.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest
from hyperdjango.database import Database
from hyperdjango.immortal import immortal
from hyperdjango.jobs.registry import registry
from hyperdjango.testkit import override_setting

from pyjobby_tests.conftest import wait_for_job_state
from pyjobby_tests.utils.front import PASSWORD, FrontClient, FrontHarness, Role

pytestmark = pytest.mark.asyncio

PAGE = Path(__file__).resolve().parents[3] / "docs" / "jobs.md"
#: A file of the example: its marker, then the fenced block it names.
_EXAMPLE_FILE = immortal(
    re.compile(
        r"<!-- jobs-example: (shop/\w+\.py) -->\n```python\n(.*?)\n```", re.DOTALL
    )
)
QUEUE = "shop.receipts"
SCHEDULE = "shop.close_stale_carts"


def example_files() -> dict[str, str]:
    """The page's example files, by path, as the page prints them."""
    files = dict(_EXAMPLE_FILE.findall(PAGE.read_text(encoding="utf-8")))
    assert set(files) == {"shop/jobs.py", "shop/app.py", "shop/seed.py"}, files
    return files


@pytest.fixture
def shop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, database_url: str
) -> Iterator[dict[str, ModuleType]]:
    """The example package, imported from the page against this database."""
    package = tmp_path / "shop"
    package.mkdir()
    (package / "__init__.py").write_text("")
    for path, source in example_files().items():
        (tmp_path / path).write_text(source + "\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    for name in ("shop", "shop.jobs", "shop.app", "shop.seed"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    with override_setting("DATABASE_URL", database_url):
        import shop.app
        import shop.jobs
        import shop.seed

        try:
            yield {"app": shop.app, "jobs": shop.jobs, "seed": shop.seed}
        finally:
            registry.forget_module("shop.jobs")


def _signed_in(app, username: str) -> FrontClient:
    client = FrontClient(app)
    client.get("/health")  # the web stack's CSRF cookie
    response = client.post(
        "/auth/login", json={"username": username, "password": PASSWORD}
    )
    assert response.status == 200, response.text()
    return client


async def test_the_complete_application_runs_as_the_page_says(
    shop: dict[str, ModuleType],
    front: FrontHarness,
    database: Database,
    live_worker,
):
    app_module = shop["app"]
    app = app_module.app
    receipts = app_module.receipts
    await app.db.connect()
    try:
        await shop["seed"].run(database)
        assert receipts.declared[0].name == SCHEDULE
        assert receipts.readiness.housekeeping == f"{QUEUE}.housekeeping"

        operator = _signed_in(app, await front.account(Role.OPERATOR))
        paid = operator.post("/orders/7/paid")
        assert paid.status == 200, paid.text()
        job_id = paid.json()["receipt_job"]
        again = operator.post("/orders/7/paid")
        assert again.json()["receipt_job"] == job_id
        row = await database.query_one(
            "SELECT job_name, queue, kwargs FROM jorb WHERE id = $1", job_id
        )
        assert (row["job_name"], row["queue"], row["kwargs"]) == (
            "send_receipt",
            QUEUE,
            {"order_id": 7},
        )

        viewer = _signed_in(app, await front.account(Role.VIEWER))
        backlog = viewer.get("/jobs/web/send_receipt")
        assert backlog.status == 200, backlog.text()
        assert backlog.json() == {"queued": 1}
        nobody = _signed_in(app, await front.account(Role.NONE))
        assert nobody.get("/jobs/web/send_receipt").status == 403

        await receipts.sync_schedules()
        fired = await receipts.fire_schedule(SCHEDULE)
        assert (
            await database.query_val("SELECT job_name FROM jorb WHERE id = $1", fired)
            == "close_stale_carts"
        )

        await live_worker(qname=QUEUE)
        receipt = await wait_for_job_state(database, job_id, ("finished",))
        assert receipt["result"] == {"order_id": 7}
        swept = await wait_for_job_state(database, fired, ("finished",))
        assert swept["result"] == 0
    finally:
        await app.db.disconnect()
