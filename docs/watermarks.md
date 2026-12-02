# Watermarks -- Fold an Append-Only Table Once per Row

`hyperdjango.watermarks` is for a job that turns an append-only table into
something else: rollups from facts, a projection from a journal, an export.
The job keeps a **watermark** -- the id of the last row it folded -- reads the
rows after it in id order, folds them, and moves the watermark. When the move
is written in the **same transaction** as the job's own writes, every row is
folded exactly once: a run that fails rolls back both, a run that commits
moves both, and a restarted job continues where the last commit left it.

```python
from hyperdjango.database import Database
from hyperdjango.watermarks import commit_batch, next_batch


async def fold_once(db: Database) -> None:
    async with db.transaction():
        batch = await next_batch("analytics.timing", AttemptTiming, db=db)
        if batch is None:
            return  # another transaction holds this watermark; it folds
        for row in batch.rows:
            ...  # the job's own writes, on db
        await commit_batch(batch, db)
```

`AttemptTiming` stands for any model with an integer `id` assigned in insert
order (`Field(primary_key=True, auto=True)`). The watermark is a row of
`hyperdjango.watermarks.Watermark` (table `hyper_watermarks`),
one per name, created by `hyper setup` like any model and written only by this
module, in the fold's own transaction.

## The two halves of a step

| Call | What it does |
| --- | --- |
| `next_batch(name, model, *, db, limit=5000, grace=, settle=)` | inside `db`'s transaction: takes the database's transaction snapshot, locks watermark `name` `FOR UPDATE SKIP LOCKED`, reads `id > last_id ORDER BY id LIMIT limit` and decides how far the fold may move. Returns a `WatermarkBatch`, or `None` when another transaction holds the watermark. |
| `commit_batch(batch, db, *, unfoldable=0)` | records the move on the watermark -- the new `last_id`, the rows folded, the ids burned and skipped, the rows the fold could not use, the hole waited on -- in the same transaction. |

Outside a transaction `next_batch` raises
`hyperdjango.watermarks.WatermarkOutsideTransactionError`: the watermark lock and
the move would end with their own statements and nothing would be exactly
once.

A `WatermarkBatch` carries the locked `watermark`, the `rows` to fold (ascending
id), the `advance` it will record, how many rows the read returned, and
`blocked` -- true when the read stopped at a hole it may not pass yet -- with
`retry_in`: how soon another step could pass it (see *Settling within a run*),
or `None` when only a running transaction's end can.

## One writer

The watermark row is locked `SKIP LOCKED`. While one transaction folds a source,
a second run of the same job -- an overlapping tick, another process -- gets
`None` from `next_batch` and stands down, instead of folding the same rows a
second time or queueing behind the first.

## Holes, and the late commit

A `BIGSERIAL` id is allocated when the row is **inserted**, not when it
commits, so ids become visible out of order. A transaction that inserted id 10
and has not committed yet leaves a hole under id 11, which is already visible.
A watermark moved past the hole would never fold row 10.

So the read folds the contiguous run after the watermark and **stops at the
first hole**, recording it on the watermark (a `PendingGap`: the watermark then,
the highest id visible then, when it was seen). A hole is passed, never
folded, in one of two ways, counted apart because they mean different things.

**Burned -- proven empty.** Routine and harmless: a rolled-back insert, an
`ON CONFLICT DO NOTHING` that spent a sequence value (every replayed idempotent
write), a sequence cache jump.

1. at least `settle` (default `DEFAULT_SETTLE`, one second) after the hole was
   first seen, the watermark records the database's transaction horizon
   (`pg_snapshot_xmax`: the first transaction id not yet assigned). Any
   transaction that allocated a missing id before the hole was seen has an id
   below that horizon by then;
2. once every transaction below the horizon has ended
   (`pg_snapshot_xmin >= horizon`), every id allocated before the hole was seen
   is committed or gone: the ids still missing hold no row and never will, and
   every hole under the recorded highest id is passed at once -- counted as
   `burned` and in `hyperdjango_watermark_ids_burned_total{watermark}`, never
   warned about.

**Skipped -- given up.** A transaction that stays open **holds** the hole, and
its row is folded when it commits -- the late commit folds once, in order. A
transaction that stays open longer than `grace` (default `DEFAULT_GRACE`, two
minutes, by the database's clock) is given up on: the hole is passed and its
row, should it ever commit, is lost to the fold -- counted as `skipped`,
stamped on the watermark (`skipped_at`, so a check can ask whether it happened
*recently* rather than ever), counted in
`hyperdjango_watermark_ids_skipped_total{watermark}` and logged at WARNING. Choose
`grace` longer than any transaction your writers hold. A hole the horizon has
proven empty is burned however long it was waited on.

**Rows the fold cannot use.** A fold that reads a row it cannot fold (its own
invariant broken -- the marketplace rollup's ledger line with no request
snapshot) says so: `commit_batch(batch, db, unfoldable=n)`. The watermark
moves past the row -- holding it would stall every row behind one broken one
-- but the watermark counts it (`unfoldable`, `unfoldable_at`,
`hyperdjango_watermark_rows_unfoldable_total{watermark}`), never silently.

### Settling within a run

A step blocked on a hole says how soon another step could pass it
(`batch.retry_in`): `settle` after a new hole (to take the horizon), at once
after the horizon was taken (the transactions below it may already have
ended), and `None` once the horizon is taken and a transaction below it still
runs. A job with time left in its run waits `retry_in` and steps again, so a
rolled-back insert costs it about `settle`, not a tick per step; only a hole a
running transaction holds waits for a later run:

```python
while time.monotonic() < deadline:
    async with db.transaction():
        batch = await next_batch("analytics.timing", AttemptTiming, db=db)
        if batch is None:
            break
        fold(batch.rows)
        await commit_batch(batch, db)
    if batch.blocked:
        wait = batch.retry_in
        if wait is None or time.monotonic() + wait.total_seconds() >= deadline:
            break
        await asyncio.sleep(wait.total_seconds())
```

The horizon is the server's: another database's long transaction on the same
PostgreSQL holds `xmin` back too.

The whole decision is `hyperdjango.watermarks.plan_advance`, a pure function
of the watermark's state (`WatermarkState`), the ids read and the database's
snapshot (`XidSnapshot`) -- unit-testable without a database.

## Lag

`hyperdjango.watermarks.oldest_unfolded` answers when the oldest row the
watermark has not folded yet was created (`None` when it has folded everything):
the fold's lag, for a dashboard or a doctor check. A watermark's `folded`,
`burned`, `skipped` and `unfoldable` columns count its life
(`folded + burned + skipped == last_id`); `skipped_at` and `unfoldable_at` say
when the last one happened; `gap_after` .. `gap_horizon` show the hole it
waits on now.

## Where it is used

The marketplace's analytics rollup job (`services/marketplace/rollups.py`)
folds attempt facts and ledger lines into rollup cells with two watermarks; its
`marketplace.analytics_lag` and `marketplace.analytics_gaps` doctor checks
read them. `scripts/test_watermarks.py` holds the platform's proofs;
`scripts/test_e2e_marketplace_rollups.py` holds a late commit end to end
(a transaction held open around a fact row, the fold waiting on it, then
folding it once; held past the grace, the hole passed and counted).

## See also

- [Batch Writer](batch-writer.md) -- the append side: rows buffered and
  written in batches, idempotent by key
- [Transactions](transactions.md) -- `db.transaction()`, which a fold step
  runs inside
- [Histogram Sketches](sketch.md) -- mergeable distributions a rollup folds
  into
