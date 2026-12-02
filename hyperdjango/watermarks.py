"""Watermarks: fold an append-only table's rows once each, in id order, restartably.

A job that turns an append-only table into something else — rollups from
facts, a projection from a journal, an export — keeps a WATERMARK: the id of
the last row it folded. It reads ``id > watermark ORDER BY id LIMIT n``,
folds those rows and moves the watermark, and when the move is in the SAME
transaction as the job's own writes the fold is exactly-once: a run that
fails rolls both back, a run that commits moves both. :class:`Watermark`
is that watermark, one row per named source, and :func:`next_batch` /
:func:`commit_batch` are the two halves of the step::

    async with db.transaction():
        batch = await next_batch("analytics.timing", AttemptTiming, db=db)
        if batch is None:
            return            # another writer holds this watermark; it folds
        fold(batch.rows)      # the job's own writes, on db
        await commit_batch(batch, db)

**One writer.** :func:`next_batch` locks the watermark row ``FOR UPDATE SKIP
LOCKED``: while one transaction folds a source, a second run of the same job
(an overlapping tick, another process) gets ``None`` and stands down instead
of folding the same rows again or waiting to.

**Holes.** A ``BIGSERIAL`` id is allocated when the row is inserted, not when
it commits, so ids become visible out of order: a transaction that inserted
id 10 and has not committed yet leaves a HOLE under id 11, which is already
visible. A watermark moved past the hole would never fold row 10. So the read
folds the contiguous run after the watermark and stops at the first hole,
recording it on the watermark (:class:`PendingGap`) with the highest id visible
then. A hole is passed, never folded, in one of two ways, and the two are
counted apart because they mean different things:

* **burned** — PROVEN empty. At least ``settle`` after the hole was first
  seen, the watermark records the database's transaction horizon
  (``pg_snapshot_xmax``: the first transaction id not yet assigned). Any
  transaction that allocated a missing id before the hole was seen has an id
  below that horizon by then — its insert followed the allocation within the
  same statement. Once every transaction below the horizon has ended
  (``pg_snapshot_xmin >= horizon``), every id allocated before the hole was
  seen is committed or gone: the ids still missing hold no row and never
  will (a rolled-back insert, an ``ON CONFLICT DO NOTHING`` that spent a
  sequence value, a sequence cache jump), and every hole under the recorded
  highest id is passed at once. Routine and harmless: counted
  (``hyperdjango_watermark_ids_burned_total{watermark}``), never warned.
* **skipped** — GIVEN UP. A transaction that stays open holds the hole — its
  row is folded when it commits. One that stays open longer than ``grace``
  (by the database's clock) is given up on: the hole is passed and its row,
  should it ever commit, is lost to the fold — counted
  (``hyperdjango_watermark_ids_skipped_total{watermark}``), logged at WARNING and
  stamped on the watermark (``skipped_at``) so a check can ask whether it
  happened recently.

A fold may also read a row it cannot fold (its own invariant broken): it
says so to :func:`commit_batch` (``unfoldable=``), and the watermark counts it
(``unfoldable``, ``unfoldable_at``,
``hyperdjango_watermark_rows_unfoldable_total{watermark}``) — the watermark never
moves past a row silently.

**Settling within a run.** A step blocked on a hole says how soon another
step could pass it (:attr:`Advance.retry_in`): ``settle`` after it was seen
(to take the horizon), at once after the horizon was taken (the transactions
below it may already have ended), and ``None`` once the horizon is taken and
a transaction below it still runs — only that transaction ending moves the
fold. A job with time left in its run waits that long and steps again,
instead of stopping for a tick per hole.

:func:`plan_advance` is the whole decision as a pure function of the watermark's
state, the ids read and the database's snapshot; the rest is its I/O.
"""

import sys
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from hyperdjango.database import Database
from hyperdjango.immortal import pin_class
from hyperdjango.ledger import insert_new_rows
from hyperdjango.logging import logger
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.telemetry.metrics import CounterVec
from hyperdjango.write_authority import authority_objects

__all__ = [
    "DEFAULT_GRACE",
    "DEFAULT_SETTLE",
    "Advance",
    "PendingGap",
    "WatermarkBatch",
    "Watermark",
    "WatermarkOutsideTransactionError",
    "WatermarkState",
    "XidSnapshot",
    "commit_batch",
    "next_batch",
    "oldest_unfolded",
    "plan_advance",
    "read_snapshot",
]

DEFAULT_GRACE = timedelta(minutes=2)
"""How long a hole is waited for before it is passed whatever holds it."""

DEFAULT_SETTLE = timedelta(seconds=1)
"""How long after a hole is seen its horizon is taken (module docstring)."""

MAX_BATCH = 50_000
"""The most rows one step reads."""


class WatermarkOutsideTransactionError(RuntimeError):
    """A watermark step outside a transaction: the watermark lock and the move
    would end with their statements and fold nothing exactly once."""


class Watermark(TimestampMixin, Model):
    """How far one named fold has read its source table.

    ``last_id`` is the highest id folded, every id at or below it folded,
    burned or skipped (``folded + burned + skipped == last_id`` over the
    watermark's life). ``burned`` counts ids proven to hold no row, ``skipped``
    ids given up on after the grace (``skipped_at``: the last time);
    ``unfoldable`` the folded rows the fold could not use (``unfoldable_at``:
    the last time). ``gap_after`` … ``gap_horizon`` are the hole the fold is
    waiting on, if any (:class:`PendingGap`). Written only by this module, in
    the fold's own transaction.
    """

    class Meta:
        table = "hyper_watermarks"
        write_authority = "hyperdjango.watermarks"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(unique=True, max_length=200)
    last_id: int = Field(default=0, big=True)
    folded: int = Field(default=0, big=True)
    burned: int = Field(default=0, big=True)
    skipped: int = Field(default=0, big=True)
    skipped_at: datetime | None = Field(default=None)
    unfoldable: int = Field(default=0, big=True)
    unfoldable_at: datetime | None = Field(default=None)
    gap_after: int | None = Field(default=None, big=True)
    gap_below: int | None = Field(default=None, big=True)
    gap_seen_at: datetime | None = Field(default=None)
    gap_horizon: int | None = Field(default=None, big=True)


@dataclass(frozen=True, slots=True)
class XidSnapshot:
    """The database's transaction horizon and clock at one instant.

    ``xmin`` — every transaction id below it has ended; ``xmax`` — the first
    id not yet assigned; ``at`` — the server's clock."""

    xmin: int
    xmax: int
    at: datetime


@dataclass(frozen=True, slots=True)
class PendingGap:
    """A hole the fold stopped at: first seen with the watermark at
    ``after`` and ``below`` the highest id visible (every missing id under it
    was allocated before ``seen_at``). ``horizon`` is ``None`` until taken
    (``settle`` after ``seen_at``)."""

    after: int
    below: int
    seen_at: datetime
    horizon: int | None = None


@dataclass(frozen=True, slots=True)
class WatermarkState:
    """A watermark's position: the last id folded and the hole it waits on."""

    last_id: int
    gap: PendingGap | None = None


@dataclass(frozen=True, slots=True)
class Advance:
    """What one read may fold: the first ``take`` ids read, and the state
    after them. ``burned`` ids were passed as holes proven empty, ``skipped``
    ids as holes given up on after the grace. ``retry_in`` — the read stopped
    at a hole another step could pass that soon (``None``: it did not stop,
    or only a running transaction's end can move it)."""

    take: int
    state: WatermarkState
    burned: int = 0
    skipped: int = 0
    retry_in: timedelta | None = None


def plan_advance(
    state: WatermarkState,
    ids: Sequence[int],
    snapshot: XidSnapshot,
    *,
    grace: timedelta = DEFAULT_GRACE,
    settle: timedelta = DEFAULT_SETTLE,
) -> Advance:
    """How far a fold may move over ``ids`` (ascending, all above
    ``state.last_id``), as the module docstring decides. Pure."""
    last = state.last_id
    gap = state.gap
    burned = skipped = take = 0
    retry_in: timedelta | None = None
    # Proven wins over given up: a hole the horizon has cleared is burned
    # however long it was waited on.
    proven = (
        gap is not None and gap.horizon is not None and snapshot.xmin >= gap.horizon
    )
    given_up = gap is not None and not proven and snapshot.at - gap.seen_at >= grace
    for index, row_id in enumerate(ids):
        if row_id <= last:
            raise ValueError(
                f"plan_advance: id {row_id} is not above the watermark {last}; "
                "the read is ids > last_id in ascending order"
            )
        if row_id == last + 1:
            last, take = row_id, index + 1
            continue
        covered = gap is not None and row_id - 1 <= gap.below
        if covered and (proven or given_up):
            if proven:
                burned += row_id - 1 - last
            else:
                skipped += row_id - 1 - last
            last, take = row_id, index + 1
            continue
        if gap is not None and covered:
            if gap.horizon is None:
                waited = snapshot.at - gap.seen_at
                if waited >= settle:
                    gap = replace(gap, horizon=snapshot.xmax)
                    retry_in = timedelta(0)
                else:
                    retry_in = settle - waited
        else:
            gap = PendingGap(after=last, below=ids[-1], seen_at=snapshot.at)
            retry_in = settle
        break
    if gap is not None and last >= gap.below:
        gap = None
    return Advance(take, WatermarkState(last, gap), burned, skipped, retry_in)


def _state_of(watermark: Watermark) -> WatermarkState:
    if (
        watermark.gap_after is None
        or watermark.gap_below is None
        or watermark.gap_seen_at is None
    ):
        return WatermarkState(watermark.last_id)
    return WatermarkState(
        watermark.last_id,
        PendingGap(
            watermark.gap_after,
            watermark.gap_below,
            watermark.gap_seen_at,
            watermark.gap_horizon,
        ),
    )


_SNAPSHOT_SQL = (
    "SELECT pg_snapshot_xmin(pg_current_snapshot())::text::bigint AS xmin, "
    "pg_snapshot_xmax(pg_current_snapshot())::text::bigint AS xmax, "
    "clock_timestamp() AS at"
)

_burned_total = CounterVec(
    "hyperdjango_watermark_ids_burned_total",
    "Ids a watermark fold passed as holes proven to hold no row, by watermark.",
    ["watermark"],
)
_skipped_total = CounterVec(
    "hyperdjango_watermark_ids_skipped_total",
    "Ids a watermark fold gave up on after its grace (a row committed there "
    "later is never folded), by watermark.",
    ["watermark"],
)
_unfoldable_total = CounterVec(
    "hyperdjango_watermark_rows_unfoldable_total",
    "Rows a watermark fold read and could not fold (its own invariant broken), "
    "by watermark.",
    ["watermark"],
)


async def read_snapshot(db: Database) -> XidSnapshot:
    """The database's transaction horizon and clock, now."""
    row = await db.query_one(_SNAPSHOT_SQL)
    return XidSnapshot(int(row["xmin"]), int(row["xmax"]), row["at"])


@dataclass(slots=True)
class WatermarkBatch[M: Model]:
    """One step of a fold: the locked watermark, the rows to fold (ascending
    id) and where the watermark moves when :func:`commit_batch` records it."""

    watermark: Watermark
    rows: list[M]
    advance: Advance
    read: int
    """How many rows the read returned (``len(rows)`` or more when it
    stopped at a hole)."""
    snapshot: XidSnapshot
    """The database's horizon and clock the step decided on."""

    @property
    def blocked(self) -> bool:
        """The read stopped at a hole it may not pass yet."""
        return self.advance.take < self.read

    @property
    def retry_in(self) -> timedelta | None:
        """Blocked: how soon another step could pass the hole (``None``:
        only a running transaction's end can — wait for a later run)."""
        return self.advance.retry_in if self.blocked else None


pin_class(WatermarkBatch)


async def _lock_watermark(name: str, db: Database) -> Watermark | None:
    await insert_new_rows(Watermark, [Watermark(name=name)], conflict=("name",), db=db)
    return (
        await Watermark.objects.using(db)
        .filter(name=name)
        .select_for_update(skip_locked=True)
        .first()
    )


async def next_batch[M: "Model"](
    name: str,
    model: type[M],
    *,
    db: Database,
    limit: int = 5000,
    grace: timedelta = DEFAULT_GRACE,
    settle: timedelta = DEFAULT_SETTLE,
) -> WatermarkBatch[M] | None:
    """Lock watermark ``name`` and read the next rows of ``model`` it may fold,
    inside ``db``'s transaction; ``None`` when another transaction holds the
    watermark. ``model`` has an integer ``id`` assigned in insert order."""
    if not db.in_transaction():
        raise WatermarkOutsideTransactionError(
            f"next_batch({name!r}) outside a transaction: take it inside "
            "`async with db.transaction():` with the fold's own writes"
        )
    if not 1 <= limit <= MAX_BATCH:
        raise ValueError(f"next_batch(limit={limit}): 1 to {MAX_BATCH} rows")
    # The snapshot first: taken before this transaction locks anything, it
    # has no id of its own to hold the horizon back.
    snapshot = await read_snapshot(db)
    watermark = await _lock_watermark(name, db)
    if watermark is None:
        return None
    rows = (
        await model.objects.using(db)
        .filter(id__gt=watermark.last_id)
        .order_by("id")
        .limit(limit)
        .all()
    )
    advance = plan_advance(
        _state_of(watermark),
        [row.id for row in rows],
        snapshot,
        grace=grace,
        settle=settle,
    )
    return WatermarkBatch(watermark, rows[: advance.take], advance, len(rows), snapshot)


async def commit_batch[M: "Model"](
    batch: WatermarkBatch[M], db: Database, *, unfoldable: int = 0
) -> None:
    """Record the batch's move on its watermark, in the fold's transaction.
    ``unfoldable`` — how many of ``batch.rows`` the fold could not use (it
    names them in its own log); counted on the watermark, never silent."""
    watermark = batch.watermark
    advance = batch.advance
    state = advance.state
    gap = state.gap
    at = batch.snapshot.at
    if not 0 <= unfoldable <= len(batch.rows):
        raise ValueError(
            f"commit_batch(unfoldable={unfoldable}): 0 to the {len(batch.rows)} "
            "rows the batch folded"
        )
    if advance.burned:
        _burned_total.inc_tuple((watermark.name,), advance.burned)
    if advance.skipped:
        _skipped_total.inc_tuple((watermark.name,), advance.skipped)
        logger.warning(
            "watermark {name}: gave up on {n} id(s) up to {last} after the grace "
            "(a row committed there later is never folded)",
            name=watermark.name,
            n=advance.skipped,
            last=state.last_id,
        )
    if unfoldable:
        _unfoldable_total.inc_tuple((watermark.name,), unfoldable)
    await (
        authority_objects(Watermark, _THIS)
        .using(db)
        .filter(id=watermark.id)
        .update(
            last_id=state.last_id,
            folded=watermark.folded + len(batch.rows),
            burned=watermark.burned + advance.burned,
            skipped=watermark.skipped + advance.skipped,
            skipped_at=at if advance.skipped else watermark.skipped_at,
            unfoldable=watermark.unfoldable + unfoldable,
            unfoldable_at=at if unfoldable else watermark.unfoldable_at,
            gap_after=None if gap is None else gap.after,
            gap_below=None if gap is None else gap.below,
            gap_seen_at=None if gap is None else gap.seen_at,
            gap_horizon=None if gap is None else gap.horizon,
        )
    )


async def oldest_unfolded(
    name: str, model: type[Model], db: Database
) -> datetime | None:
    """When the oldest row watermark ``name`` has not folded yet was created
    (``None`` when it has folded everything): the fold's lag."""
    watermark = await Watermark.objects.using(db).filter(name=name).first()
    last = 0 if watermark is None else watermark.last_id
    row = (
        await model.objects.using(db)
        .filter(id__gt=last)
        .order_by("id")
        .values("created_at")
        .first()
    )
    return None if row is None else row["created_at"]


_THIS = sys.modules[__name__]
