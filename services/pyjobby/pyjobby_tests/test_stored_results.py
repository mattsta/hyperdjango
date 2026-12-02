"""Stored results: a job's result kept in a storage, only a pointer in ``jorb.result``.

- ``@job(result_store=...)``: the result is written through the storage, its
  row records the store, path, size and SHA-256, ``jorb.result`` is the
  pointer, and ``wait_for_result`` / ``get_job_result`` give the value back;
- ``@dag(result_store=...)``: every node's result is stored; a downstream
  node's binding and ``self.run.upstream`` read it back; a mapped node's
  children are stored and its collected list resolves element by element,
  while the list a node maps over stays inline (the gate expands it);
- refusals, by name: an object whose bytes changed (``StoredResultCorrupt``),
  an object gone (``StoredResultMissing``) -- to the reader, and to a
  downstream node, dead-lettered before its task runs; a run whose store this
  process does not declare, at claim; an inline result shaped like a pointer;
- retention: deleting the job (retention, or an operator) leaves its row with
  no job, and the sweep deletes the object, then the row; a row its job never
  pointed at is deleted once the job stopped running; one it points at is
  settled and kept;
- the codec gives back exactly what it was given, or refuses by name.
"""

from __future__ import annotations

import hashlib

import pytest
from hyperdjango.appload import load_app
from hyperdjango.database import Database
from hyperdjango.jobs import DagRunState, Job, JobFailedError, dag, job
from hyperdjango.jobs.admin_api import AdminAPI
from hyperdjango.jobs.client import JobClient
from hyperdjango.jobs.monitor import sweep_expired_jobs
from hyperdjango.jobs.stored_results import (
    STORED_KEY,
    StoredResultCorrupt,
    StoredResultMissing,
    StoredResults,
    report_undeclared_orphans,
    result_stores,
    sweep_stored_results,
)
from hyperdjango.jobs.testing import run_dag_inline, run_inline
from hyperdjango.storage import MemoryStorage

#: The storage every store in this file writes to: read back in the tests.
STORAGE = MemoryStorage()
OWN = StoredResults(STORAGE, name="tsr_own", prefix="tsr/own")
RUNS = StoredResults(STORAGE, name="tsr_runs", prefix="tsr/runs")


@job(name="tsr_rows", result_store=OWN)
async def rows(n: int) -> list[dict[str, int]]:
    return [{"i": i} for i in range(n)]


@job(name="tsr_sum")
class Sum(Job):
    async def task(self, rows: list[dict[str, int]]) -> dict[str, int | bool]:
        assert self.run is not None
        return {
            "sum": sum(r["i"] for r in rows),
            "seen_by_run": self.run.upstream["tsr_rows"] == rows,
        }


@dag(name="tsr.own")
def own_store() -> None:
    Sum.node(rows=rows.node(n=100))


@job(name="tsr_numbers")
async def numbers(n: int) -> list[int]:
    return list(range(n))


@job(name="tsr_square")
async def square(x: int) -> dict[str, int]:
    return {"square": x * x}


@job(name="tsr_total")
async def total(squares: list[dict[str, int]]) -> int:
    return sum(s["square"] for s in squares)


@dag(name="tsr.runs", result_store=RUNS)
def run_store() -> None:
    listed = numbers.node(n=4)
    squares = square.expand(x=listed)
    total.node(squares=squares)


@job(name="tsr_pointer")
async def pointer_shaped() -> dict[str, int]:
    return {STORED_KEY: 1}


async def _row(database: Database, job_id: int) -> dict:
    return await database.query_one(
        "SELECT s.* FROM jorb_stored_result s WHERE s.job_id = $1", job_id
    )


async def test_a_jobs_result_goes_to_its_store_and_reads_back(database: Database):
    value = await run_inline(rows, using=database, n=50)
    assert value == [{"i": i} for i in range(50)]
    job_id = await database.query_val("SELECT id FROM jorb")
    row = await _row(database, job_id)
    assert await database.query_val(
        "SELECT result FROM jorb WHERE id = $1", job_id
    ) == {STORED_KEY: row["id"]}
    data = await STORAGE.open(row["path"])
    assert row["store"] == "tsr_own" and row["path"].startswith(f"tsr/own/{job_id}/")
    # the recorded digest, checked by an independent SHA-256
    digest = hashlib.sha256(data).hexdigest()
    assert (row["size_bytes"], row["sha256"]) == (len(data), digest)
    client = JobClient(database)
    assert await client.wait_for_result(job_id, timeout=5) == value
    assert await client.get_job_result(job_id) == value


async def test_a_downstream_node_and_the_run_read_a_stored_upstream(database: Database):
    run = await run_dag_inline(own_store, using=database)
    assert run.state is DagRunState.FINISHED
    assert run.result("tsr_sum") == {"sum": sum(range(100)), "seen_by_run": True}
    assert run.result("tsr_rows") == [{"i": i} for i in range(100)]
    # only the job declaring a store stored: its downstream's result is inline
    assert await database.query_val("SELECT count(*) FROM jorb_stored_result") == 1


async def test_a_dags_store_keeps_every_node_but_the_list_it_maps_over(
    database: Database,
):
    run = await run_dag_inline(run_store, using=database)
    assert run.state is DagRunState.FINISHED
    assert run.result("tsr_total") == 0 + 1 + 4 + 9
    assert run.result("tsr_square") == [{"square": x * x} for x in range(4)]
    inline = await database.query_val(
        "SELECT result FROM jorb WHERE dag_node = 'tsr_numbers'"
    )
    assert inline == [0, 1, 2, 3]  # the gate expanded it in the database
    stored = await database.query(
        "SELECT j.dag_node, j.map_index FROM jorb_stored_result s "
        "JOIN jorb j ON j.id = s.job_id ORDER BY j.dag_node, j.map_index"
    )
    assert [(r["dag_node"], r["map_index"]) for r in stored] == [
        ("tsr_square", 0),
        ("tsr_square", 1),
        ("tsr_square", 2),
        ("tsr_square", 3),
        ("tsr_total", None),
    ]
    assert (
        await database.query_val(
            "SELECT result_store FROM jorb_dag WHERE id = $1", run.dag_id
        )
        == "tsr_runs"
    )


async def test_a_changed_or_missing_object_is_refused_by_name(database: Database):
    await run_inline(rows, using=database, n=3)
    job_id = await database.query_val("SELECT id FROM jorb")
    row = await _row(database, job_id)
    client = JobClient(database)
    await STORAGE.delete(row["path"])
    await STORAGE.save(row["path"], b'[{"i": 9}]')
    with pytest.raises(StoredResultCorrupt, match="tsr_own") as corrupt:
        await client.wait_for_result(job_id, timeout=5)
    assert row["sha256"] in str(corrupt.value) and row["path"] in str(corrupt.value)
    await STORAGE.delete(row["path"])
    with pytest.raises(StoredResultMissing, match="has no object"):
        await client.get_job_result(job_id)


async def test_a_node_whose_upstream_reads_back_wrong_is_dead_lettered_before_it_runs(
    database: Database, monkeypatch: pytest.MonkeyPatch
):
    real_save = STORAGE.save

    async def tampering_save(name: str, content: bytes) -> str:
        return await real_save(name, content.replace(b"99", b"98"))

    monkeypatch.setattr(STORAGE, "save", tampering_save)
    # the drive's own read of the finished node's result refuses it too
    with pytest.raises(StoredResultCorrupt, match="tsr_own"):
        await run_dag_inline(own_store, using=database)
    states = {
        r["dag_node"]: r["state"]
        for r in await database.query("SELECT dag_node, state FROM jorb")
    }
    assert states == {"tsr_rows": "finished", "tsr_sum": "dead_lettered"}
    assert await database.query_val("SELECT state FROM jorb_dag") == "failed"
    error = await database.query_one(
        "SELECT error_message, started_at FROM jorb WHERE dag_node = 'tsr_sum'"
    )
    assert "SHA-256" in error["error_message"] and error["started_at"] is None


async def test_a_run_whose_store_is_not_declared_here_is_refused_at_claim(
    database: Database,
):
    result_stores.unregister("tsr_runs")
    try:
        run = await run_dag_inline(run_store, using=database)
    finally:
        result_stores.register("tsr_runs", RUNS)
    assert run.state is DagRunState.FAILED
    error = await database.query_val(
        "SELECT error_message FROM jorb WHERE dag_node = 'tsr_numbers'"
    )
    assert "store 'tsr_runs'" in error and "does not declare" in error


async def test_an_inline_result_shaped_like_a_pointer_is_refused(database: Database):
    with pytest.raises(JobFailedError, match="stored-result pointer"):
        await run_inline(pointer_shaped, using=database)


async def test_retention_deletes_the_objects_with_their_jobs(database: Database):
    for n in (1, 2, 3):
        await run_inline(rows, using=database, n=n)
    paths = [
        r["path"]
        for r in await database.query("SELECT path FROM jorb_stored_result ORDER BY id")
    ]
    assert all([await STORAGE.exists(p) for p in paths])
    # Nothing has aged out yet: a sweep settles what its job points at.
    assert await sweep_stored_results(database, grace_seconds=0) == 3
    assert (
        await database.query_val(
            "SELECT count(*) FROM jorb_stored_result WHERE settled"
        )
        == 3
    )
    # Retention deletes the jobs (a zero window): the rows lose their job...
    await database.execute("UPDATE jorb SET finished_at = now() - interval '2 days'")
    assert await sweep_expired_jobs(database, retention_days=1) == 3
    assert (
        await database.query_val(
            "SELECT count(*) FROM jorb_stored_result WHERE job_id IS NULL"
        )
        == 3
    )
    # ...and the sweep deletes their objects, then the rows: no orphans.
    assert await sweep_stored_results(database) == 3
    assert await database.query_val("SELECT count(*) FROM jorb_stored_result") == 0
    assert not any([await STORAGE.exists(p) for p in paths])


async def test_a_result_its_job_never_pointed_at_is_swept_once_the_job_stopped(
    database: Database,
):
    await run_inline(rows, using=database, n=2)
    job_id = await database.query_val("SELECT id FROM jorb")
    # An attempt that wrote its object and never recorded the pointer (it was
    # superseded): the job's result is someone else's answer.
    await database.execute("UPDATE jorb SET result = '[]'::jsonb WHERE id = $1", job_id)
    path = (await _row(database, job_id))["path"]
    # within the grace it is left alone
    assert await sweep_stored_results(database) == 0
    assert await STORAGE.exists(path)
    assert await sweep_stored_results(database, grace_seconds=0) == 1
    assert not await STORAGE.exists(path)
    assert await database.query_val("SELECT count(*) FROM jorb_stored_result") == 0


async def test_views_show_where_a_result_is_stored_and_read_it(
    database: Database, web_admin_client
):
    """A job view used to show only the ``{"$stored": id}`` pointer. The job
    API now says what it points at -- store, path, size, SHA-256 -- and
    ``GET /api/jobs/{id}/result`` reads the value through the engine's own
    resolution (checked against the row); a changed object is a 409 naming
    the mismatch, a missing one a 404."""
    expected = [{"i": i} for i in range(3)]
    await run_inline(rows, using=database, n=3)
    job_id = await database.query_val("SELECT id FROM jorb WHERE job_name = 'tsr_rows'")
    job = await AdminAPI(database).get_job(job_id)
    assert job is not None
    (stored,) = job["result_stored"]
    row = await _row(database, job_id)
    assert stored["store"] == "tsr_own" and stored["path"] == row["path"]
    assert (
        stored["size_bytes"] == row["size_bytes"] and stored["sha256"] == row["sha256"]
    )

    response = web_admin_client.get(f"/api/jobs/{job_id}/result")
    assert response.status == 200 and response.json() == expected

    page = web_admin_client.get(f"/api/jobs/{job_id}/detail")
    assert page.status == 200 and f"/api/jobs/{job_id}/result" in page.text()

    await STORAGE.delete(row["path"])
    await STORAGE.save(row["path"], b"[]")
    changed = web_admin_client.get(f"/api/jobs/{job_id}/result")
    assert changed.status == 409, changed.text()
    await STORAGE.delete(row["path"])
    gone = web_admin_client.get(f"/api/jobs/{job_id}/result")
    assert gone.status == 404, gone.text()


async def test_a_store_this_process_does_not_declare_is_named_not_lost(
    database: Database,
):
    """A monitor that does not import the module declaring a store cannot
    delete that store's objects: their rows stay (nothing is dropped
    without its object), the sweep names the store and the remedy, and once
    the store is declared here -- what ``hyper jobs monitor --app`` does by
    importing the application -- the same sweep deletes them."""
    await run_inline(rows, using=database, n=2)
    path = (await database.query_one("SELECT path FROM jorb_stored_result"))["path"]
    await database.execute("DELETE FROM jorb")  # retention: the job is gone
    result_stores.unregister("tsr_own")
    try:
        assert await report_undeclared_orphans(database) == {"tsr_own": 1}
        await sweep_stored_results(database)
        assert await STORAGE.exists(path)
        assert await database.query_val("SELECT count(*) FROM jorb_stored_result") == 1
    finally:
        result_stores.register("tsr_own", OWN)
    assert await report_undeclared_orphans(database) == {}
    assert await sweep_stored_results(database) == 1
    assert not await STORAGE.exists(path)


def test_monitor_app_loading_declares_the_apps_stores():
    """``hyper jobs monitor --app`` loads the application through the one
    loader, and importing it is what declares the stores its job modules
    name: the fixture application's own store is unknown here until then."""
    assert "wr_exports" not in result_stores.names()
    load_app("pyjobby_tests.worker_app_resources:app")
    assert "wr_exports" in result_stores.names()


def test_the_codec_gives_back_what_it_was_given_or_refuses():
    for value in (
        None,
        "",
        "ünïcödé  ",
        0,
        -(2**63),
        1.5,
        True,
        [1, [2, {"k": None}]],
        {"b": 1, "a": 2},
    ):
        back = OWN.decode(OWN.encode(value))
        assert back == value and type(back) is type(value)
        if isinstance(value, dict):
            assert list(back) == list(value)  # key order kept
    # refused as the inline result's bind refuses it (the same encoder)
    for refused in (float("nan"), b"bytes", {1: "int key"}, {"s": {1, 2}}):
        with pytest.raises((ValueError, TypeError)):
            OWN.encode(refused)
    with pytest.raises(ValueError, match="store's name"):
        StoredResults(STORAGE, name="no spaces")
    with pytest.raises(ValueError, match="prefix"):
        StoredResults(STORAGE, name="tsr_x", prefix="../escape")
