"""Round-trip audit, sketch family: a histogram's bytes, its bytea column and its API text give it back whole.

# hyper-test: db_isolated

Run: uv run hyper-test roundtrip_sketch

What this holds
---------------
``hyperdjango.sketch.ExpHistogram`` has one codec (``encode``/``decode``) and
``hyperdjango.fields.HistogramField`` carries it over two boundaries:

* **bytes** — ``encode`` → ``decode`` under the same spec;
* **storage** — ``apply_to_db`` → a bind into a ``bytea`` column →
  read back → ``apply_from_db``;
* **API** — ``to_representation`` → the platform JSON writer and parser →
  ``to_internal_value``.

Each codec is run over the shared corpus by recording the sample as ONE
observation: a histogram records non-negative ints up to 2**63 - 1, and every
other value — a negative, a bool, a float, a big int, text, a date — must be
refused by name at ``add``, never stored as something else. What comes back
must be the whole histogram (compared field by field) and its exact
``min == max == sum`` must be the sample. Then whole histograms — many values,
a zero bucket, an overflow bucket, a downscaled one — go through the column
and the API and must come back equal, byte for byte, and a row a hostile
writer put in the column is refused on read, not decoded into something else.

Peak RSS: ~110 MB — one pool of two connections; the largest value is one
histogram encoding (≤ 2.6 KiB).
"""

import asyncio
import random
from collections.abc import Callable

from hyperdjango.database import Database, set_db
from hyperdjango.db.pgzig_connection import DatabaseError
from hyperdjango.fields import (
    HistogramField,
    apply_from_db,
    apply_to_db,
    create_field,
)
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    Field,
    Model,
    create_table_for_model,
    generate_ddl_for_model,
)
from hyperdjango.native import fast_json_dumps, fast_json_loads
from hyperdjango.sketch import (
    COST_NANO,
    LATENCY_US,
    ExpHistogram,
    SketchDecodeError,
    SketchSpec,
)
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.roundtrip import CORPUS, Codec, Kind, Sample, Value, run_audit
from hyperdjango.testkit.tablereset import reset_named_tables

DB_URL = isolated_database_url()
TABLE = "rt_sketch_histogram"
FIELD = HistogramField(spec=LATENCY_US)
_REFUSALS: tuple[type[BaseException], ...] = (TypeError, ValueError, DatabaseError)


def _one(value: Value) -> ExpHistogram:
    """A histogram of one observation; ``add`` refuses what it does not take."""
    h = ExpHistogram(LATENCY_US)
    h.add(value)  # type: ignore[arg-type]  # the corpus is every kind, on purpose
    return h


def _read_back(sent: ExpHistogram, got: ExpHistogram, sample: Sample) -> Value:
    """The sample when ``got`` is ``sent`` whole; otherwise what differs."""
    if got == sent and got.min == got.max == got.sum == sample.value:
        return sample.value
    return f"changed: {got!r}"


def _bytes_trip(sample: Sample) -> Value:
    h = _one(sample.value)
    return _read_back(h, ExpHistogram.decode(LATENCY_US, h.encode()), sample)


def _storage_trip(
    loop: asyncio.AbstractEventLoop, db: Database
) -> Callable[[Sample], Value]:
    def trip(sample: Sample) -> Value:
        h = _one(sample.value)
        got = loop.run_until_complete(_store_and_load(db, h))
        return _read_back(h, got, sample)

    return trip


async def _store_and_load(db: Database, h: ExpHistogram) -> ExpHistogram:
    await reset_named_tables(db, [TABLE])
    await db.execute(f"INSERT INTO {TABLE} (v) VALUES ($1)", apply_to_db(FIELD, h))
    raw = (await db.query_one(f"SELECT v FROM {TABLE}"))["v"]
    got = apply_from_db(FIELD, raw)
    assert type(got) is ExpHistogram
    return got


def _api_trip(sample: Sample) -> Value:
    h = _one(sample.value)
    wire = fast_json_loads(fast_json_dumps(FIELD.to_representation(h)))
    got = FIELD.to_internal_value(wire)
    assert type(got) is ExpHistogram
    return _read_back(h, got, sample)


def _whole_histograms() -> tuple[tuple[str, ExpHistogram], ...]:
    rng = random.Random(20260927)
    many = ExpHistogram(LATENCY_US)
    for _ in range(2000):
        many.add(rng.randint(1, 3_600_000_000), rng.randint(1, 5))
    edges = ExpHistogram(LATENCY_US)
    for v in (0, 0, 1, 2, 3_600_000_000, 3_600_000_001, 2**63 - 1):
        edges.add(v)
    wide = ExpHistogram(COST_NANO)
    for v in (1, 10**6, 10**12, 10**15):
        wide.add(v)
    return (
        ("empty", ExpHistogram(LATENCY_US)),
        ("2000 random latencies with weights", many),
        ("zero and overflow buckets at both ends", edges),
        ("a downscaled COST_NANO histogram", wide),
    )


async def _whole(db: Database) -> None:
    for label, h in _whole_histograms():
        field = HistogramField(spec=h.spec)
        await reset_named_tables(db, [TABLE])
        await db.execute(f"INSERT INTO {TABLE} (v) VALUES ($1)", apply_to_db(field, h))
        raw = (await db.query_one(f"SELECT v FROM {TABLE}"))["v"]
        check(
            f"bytea column holds the exact encoding: {label}",
            raw == h.encode(),
            f"{len(raw)} vs {len(h.encode())} bytes",
        )
        check(f"bytea column reads back equal: {label}", apply_from_db(field, raw) == h)
        wire = fast_json_loads(fast_json_dumps(field.to_representation(h)))
        check(f"API text reads back equal: {label}", field.to_internal_value(wire) == h)
    # A row written around the field: another spec's bytes, and garbage.
    other = ExpHistogram(SketchSpec("other", 3))
    other.add(5)
    for label, raw_in in (
        ("another spec's encoding", other.encode()),
        ("arbitrary bytes", b"\x01\xde\xad\xbe\xef\x00"),
    ):
        await reset_named_tables(db, [TABLE])
        await db.execute(f"INSERT INTO {TABLE} (v) VALUES ($1)", raw_in)
        raw = (await db.query_one(f"SELECT v FROM {TABLE}"))["v"]
        try:
            got = apply_from_db(FIELD, raw)
        except SketchDecodeError as exc:
            check(f"a column holding {label} is refused on read ({exc})", True)
            continue
        check(f"a column holding {label} is refused on read", False, repr(got))


def _codecs(loop: asyncio.AbstractEventLoop, db: Database) -> tuple[Codec, ...]:
    everything = frozenset(Kind)
    return (
        Codec(
            name="ExpHistogram encode/decode",
            trip=_bytes_trip,
            carries=frozenset(),
            covers=("hyperdjango/sketch.py:ExpHistogram",),
            refusals=_REFUSALS,
            kinds=everything,
        ),
        Codec(
            name="HistogramField storage",
            trip=_storage_trip(loop, db),
            carries=frozenset(),
            covers=("hyperdjango/fields.py:HistogramField",),
            refusals=_REFUSALS,
            kinds=everything,
        ),
        Codec(
            name="HistogramField API",
            trip=_api_trip,
            carries=frozenset(),
            covers=("hyperdjango/fields.py:HistogramField.to_representation",),
            refusals=_REFUSALS,
            kinds=everything,
        ),
    )


def _nonnegative_ints_are_lossless() -> None:
    """``carries`` cannot name 'the non-negative ints' (INT also holds -1), so
    the promise is checked here: every such corpus value comes back whole."""
    ints = [
        s
        for s in CORPUS
        if type(s.value) is int and 0 <= s.value <= 2**63 - 1  # noqa: PLR2004
    ]
    lost = [
        s.label for s in ints if _bytes_trip(s) != s.value or _api_trip(s) != s.value
    ]
    check(
        f"every non-negative int in the corpus up to 2**63 - 1 is carried ({len(ints)} values)",
        not lost and len(ints) >= 4,
        repr(lost),
    )


class RtSketchRollup(TimestampMixin, Model):
    """A rollup row: one histogram column, as analytics tables declare it."""

    class Meta:
        table = "rt_sketch_rollups"

    id: int = Field(primary_key=True, auto=True)
    cell: str = Field(max_length=200)
    h_e2e: ExpHistogram | None = create_field(
        HistogramField(spec=LATENCY_US), default=None
    )


async def _through_the_model(db: Database) -> None:
    ddl = " ".join(generate_ddl_for_model(RtSketchRollup))
    check("a HistogramField column is bytea in the model's DDL", "bytea" in ddl, ddl)
    await create_table_for_model(RtSketchRollup, db=db, drop=True)
    for label, h in _whole_histograms()[:3]:
        row = RtSketchRollup(cell=label, h_e2e=h)
        await row.save()
        back = await RtSketchRollup.objects.get(id=row.id)
        check(f"a model row reads its histogram back equal: {label}", back.h_e2e == h)
    empty = RtSketchRollup(cell="none")
    await empty.save()
    back = await RtSketchRollup.objects.get(id=empty.id)
    check("a NULL histogram column reads back as None", back.h_e2e is None)


def main() -> bool:
    loop = asyncio.new_event_loop()
    db = Database(DB_URL, max_size=2)
    loop.run_until_complete(db.connect())
    set_db(db)
    try:
        loop.run_until_complete(_through_the_model(db))
        loop.run_until_complete(db.execute(f"DROP TABLE IF EXISTS {TABLE}"))
        loop.run_until_complete(
            db.execute(f"CREATE TABLE {TABLE} (v {FIELD.db_type()})")
        )
        run_audit(_codecs(loop, db))
        _nonnegative_ints_are_lossless()
        loop.run_until_complete(_whole(db))
    finally:
        loop.run_until_complete(db.disconnect())
        loop.close()
    return finish()


if __name__ == "__main__":
    run_main(main)
