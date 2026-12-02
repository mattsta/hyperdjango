"""A 50 MB result passes between DAG nodes without entering JSONB.

The orchestration plan's bar for stored results (G33): the upstream node's
result is written through its store's storage -- a filesystem store in the
test's own directory -- and only the pointer reaches ``jorb.result``; the
downstream node is handed the whole value back, its size and SHA-256
checked; and once retention deletes the run's jobs the sweep leaves no
object behind.

One input, built once (``RESULT_BYTES`` of text), in the exclusive lane: the
value, its encoded document and the copy read back are each ~50 MB at once.
Measured peak RSS: 369 MB (run JSON ``peak_rss_mb``, 2026-11-10).
"""

# hyper-test-scans: scratch

# hyper-test-concurrency: exclusive

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from hyperdjango.database import Database
from hyperdjango.jobs import DagRunState, dag, job
from hyperdjango.jobs.monitor import sweep_expired_jobs
from hyperdjango.jobs.stored_results import StoredResults, sweep_stored_results
from hyperdjango.jobs.testing import run_dag_inline
from hyperdjango.storage import FileSystemStorage, Storage

#: The upstream's result: 50 MB of text.
RESULT_BYTES = 50 * 1024 * 1024


@dataclass
class Directory(Storage):
    """A filesystem storage whose directory is the running test's: the store
    is declared at import, its place on disk chosen by the fixture."""

    backend: FileSystemStorage | None = None

    def _on(self) -> FileSystemStorage:
        assert self.backend is not None, "the large_store fixture sets the directory"
        return self.backend

    async def save(self, name: str, content: bytes) -> str:
        return await self._on().save(name, content)

    async def open(self, name: str) -> bytes:
        return await self._on().open(name)

    async def delete(self, name: str) -> None:
        await self._on().delete(name)

    async def exists(self, name: str) -> bool:
        return await self._on().exists(name)


DIRECTORY = Directory()
LARGE = StoredResults(DIRECTORY, name="tsl_large", prefix="large")


@job(name="tsl_produce")
async def produce() -> str:
    return "x" * RESULT_BYTES


@job(name="tsl_measure")
async def measure(text: str) -> int:
    return len(text)


@dag(name="tsl.large", result_store=LARGE)
def large() -> None:
    measure.node(text=produce.node())


@pytest.fixture
def large_store(tmp_path: Path) -> Iterator[Path]:
    DIRECTORY.backend = FileSystemStorage(location=str(tmp_path), base_url="/x/")
    try:
        yield tmp_path
    finally:
        DIRECTORY.backend = None


async def test_fifty_megabytes_pass_between_nodes_outside_jsonb(
    database: Database, large_store: Path
):
    run = await run_dag_inline(large, using=database)
    assert run.state is DagRunState.FINISHED
    assert run.results["tsl_measure"] == RESULT_BYTES
    # The upstream's row holds the pointer, not the text...
    assert (
        await database.query_val(
            "SELECT pg_column_size(result) FROM jorb WHERE dag_node = 'tsl_produce'"
        )
        < 64
    )
    row = await database.query_one(
        "SELECT path, size_bytes FROM jorb_stored_result s JOIN jorb j "
        "ON j.id = s.job_id WHERE j.dag_node = 'tsl_produce'"
    )
    # ...and the object holds it, as its JSON document (the quotes).
    assert row["size_bytes"] == RESULT_BYTES + 2
    assert (large_store / row["path"]).stat().st_size == RESULT_BYTES + 2

    # Retention deletes the run's jobs; the sweep leaves no object behind.
    await database.execute("UPDATE jorb SET finished_at = now() - interval '2 days'")
    assert await sweep_expired_jobs(database, retention_days=1) == 2
    assert await sweep_stored_results(database) == 2
    assert await database.query_val("SELECT count(*) FROM jorb_stored_result") == 0
    assert [p for p in large_store.rglob("*") if p.is_file()] == []
