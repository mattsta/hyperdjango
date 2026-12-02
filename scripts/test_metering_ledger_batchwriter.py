# hyper-test: db_isolated
"""The batch writer's retry cannot duplicate a row, and its bound is counted.

What was wrong: ``BatchWriter`` re-buffered the whole batch on ANY exception
from its persister. An exception does not mean the INSERT did not happen — the
COMMIT can succeed and the reply be lost — and the rows carried nothing a
second INSERT could recognise, so the retry wrote every row of the batch a
second time. Audit logs are append-only, so a duplicated denial row is
permanent. And when the bound on the buffer dropped rows, that was a log line
and nothing else: no series an operator could alert on.

The writer now buffers through :class:`hyperdjango.ledger.BufferedLedger`,
which gives every row a key when it is recorded and keeps it across retries;
the persister stores the key in a unique column and inserts with
``ON CONFLICT DO NOTHING`` (:func:`hyperdjango.ledger.insert_new_rows`).

What this proves, against a real table:

- a flush whose COMMIT landed but which then raised leaves the rows buffered,
  and the retry writes each row exactly once — not twice;
- a flush that failed before writing keeps every row and the retry writes
  them all;
- ``insert_new_rows`` returns only the rows it actually inserted, so a replay
  of committed keys reports nothing new;
- rows dropped at the bound are counted in
  ``hyperdjango_ledger_rows_dropped_total`` under the writer's name.

Run: uv run hyper-test metering_ledger_batchwriter
"""

import asyncio

from hyperdjango.batchwriter import BatchWriter
from hyperdjango.database import Database, set_db
from hyperdjango.ledger import LedgerEntry, _rows_dropped, insert_new_rows
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.telemetry import metrics as tel_metrics
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()


class WriterRow(TimestampMixin, Model):
    class Meta:
        table = "ledger_writer_rows"

    id: int = Field(primary_key=True, auto=True)
    note: str = Field(default="")
    idempotency_key: str | None = Field(default=None, unique=True)


class _Persister:
    """Writes through the keyed insert; can fail before or after the write."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.fail_before = False
        self.fail_after = False

    async def persist(self, entries: list[LedgerEntry[WriterRow]]) -> None:
        if self.fail_before:
            raise ConnectionError("database unreachable")
        rows: list[WriterRow] = []
        for entry in entries:
            entry.row.idempotency_key = entry.key
            rows.append(entry.row)
        await insert_new_rows(
            WriterRow, rows, conflict=("idempotency_key",), db=self.db
        )
        if self.fail_after:
            # The INSERT committed (autocommit statement); the caller never
            # hears so. This is the lost-reply case.
            raise ConnectionError("connection reset after COMMIT")


async def _notes(db: Database) -> list[str]:
    rows = await db.query("SELECT note FROM ledger_writer_rows ORDER BY note")
    return [r["note"] for r in rows]


async def test_lost_reply_retry_writes_once(db: Database) -> None:
    await db.execute("DELETE FROM ledger_writer_rows")
    persister = _Persister(db)
    writer: BatchWriter[WriterRow] = BatchWriter(
        persister.persist,
        flush_batch=3,
        flush_interval_seconds=1e9,
        name="ledger_test_lost_reply",
        in_transaction=lambda: False,
    )
    persister.fail_after = True
    for note in ("a", "b", "c"):
        await writer.record(WriterRow(note=note))
    check(
        "the rows reached the table on the failed flush",
        await _notes(db) == ["a", "b", "c"],
        str(await _notes(db)),
    )
    check(
        "and are still buffered, because the writer was told it failed",
        writer.pending_count() == 3,
        str(writer.pending_count()),
    )
    persister.fail_after = False
    await writer.flush_pending()
    notes = await _notes(db)
    check(
        "the retry writes each row exactly once",
        notes == ["a", "b", "c"],
        f"table holds {notes}",
    )
    check("and the buffer is empty", writer.pending_count() == 0)


async def test_failure_before_write_keeps_every_row(db: Database) -> None:
    await db.execute("DELETE FROM ledger_writer_rows")
    persister = _Persister(db)
    writer: BatchWriter[WriterRow] = BatchWriter(
        persister.persist,
        flush_batch=2,
        flush_interval_seconds=1e9,
        name="ledger_test_down",
        in_transaction=lambda: False,
    )
    persister.fail_before = True
    for note in ("x", "y"):
        await writer.record(WriterRow(note=note))
    check("nothing written while down", await _notes(db) == [])
    check("both rows kept", writer.pending_count() == 2)
    persister.fail_before = False
    await writer.flush_pending()
    check(
        "the retry writes both", await _notes(db) == ["x", "y"], str(await _notes(db))
    )


async def test_insert_new_rows_reports_only_new(db: Database) -> None:
    await db.execute("DELETE FROM ledger_writer_rows")
    first = await insert_new_rows(
        WriterRow,
        [
            WriterRow(note="p", idempotency_key="k1"),
            WriterRow(note="q", idempotency_key="k2"),
        ],
        conflict=("idempotency_key",),
        db=db,
    )
    check("both rows inserted the first time", len(first) == 2, str(len(first)))
    check(
        "and carry their database ids",
        all(isinstance(r.id, int) for r in first),
        str([r.id for r in first]),
    )
    again = await insert_new_rows(
        WriterRow,
        [
            WriterRow(note="p2", idempotency_key="k1"),
            WriterRow(note="r", idempotency_key="k3"),
        ],
        conflict=("idempotency_key",),
        db=db,
    )
    check(
        "a replayed key inserts nothing; only the new key is reported",
        [r.idempotency_key for r in again] == ["k3"],
        str([r.idempotency_key for r in again]),
    )
    check(
        "and the committed row is untouched",
        await _notes(db) == ["p", "q", "r"],
        str(await _notes(db)),
    )


async def test_drops_at_the_bound_are_counted(db: Database) -> None:
    persister = _Persister(db)
    persister.fail_before = True
    name = "ledger_test_bound"
    writer: BatchWriter[WriterRow] = BatchWriter(
        persister.persist,
        flush_batch=10_000,
        flush_interval_seconds=1e9,
        name=name,
        in_transaction=lambda: False,
        max_pending=2,
    )
    before = _rows_dropped.value((name,)) or 0
    for i in range(5):
        await writer.record(WriterRow(note=f"n{i}"))
    after = _rows_dropped.value((name,)) or 0
    check("the buffer holds its bound", writer.pending_count() == 2)
    check(
        "the three rows dropped are counted under the writer's name",
        after - before == 3,
        f"counted {after - before}",
    )


async def run_tests() -> None:
    tel_metrics.enable()
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await create_table_for_model(WriterRow, db=db, drop=True)
        print("\n── a retry cannot duplicate ──")
        await test_lost_reply_retry_writes_once(db)
        await test_failure_before_write_keeps_every_row(db)
        await test_insert_new_rows_reports_only_new(db)
        print("\n── the bound is counted ──")
        await test_drops_at_the_bound_are_counted(db)
    finally:
        tel_metrics.disable()
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
