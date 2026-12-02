"""The order book's input feed: every write that can move an ask says so.

The book (:mod:`services.marketplace.book`) is RECOMPUTED per instrument
from the tables the quote path reads, and diffed against its last state —
never folded from deltas, because ending an interval is an UPDATE of its
row (an offer closed early, a reservation cancelled, a spot policy ended),
which no id watermark sees. What tells the job WHICH instruments to
recompute is one keyed generation, ``mkt-book-inputs``, keyed by catalog
model: every writer that can move an ask or who may see it raises the
models it touched as the LAST statement of its transaction —

  offer publish and close (and the offer-index rebuild they run), listing
  and provider state, a deployment's promise (it rebuilds the index), card
  publish (with the offer), dated window exceptions, access rules,
  promotions, contracts, a deployment's declared capacity, a reservation
  and its cancellation, and every spot write (which raises ``mkt-spot``
  too).

:func:`book_inputs_moved` is the one helper: it names what was touched
(models, offers, listings, providers or deployments — resolved to models
in one read), notifies the book's channel (:data:`BOOK_INPUTS_CHANNEL`,
delivered at COMMIT: the job's LISTEN wake) and raises each model's key in
ascending order. :data:`EVERY_MODEL` (key 0) is a write whose reach is the
whole catalog — a platform promotion, a platform or customer contract —
and makes the job recompute every instrument.

Why last: the watch's counter row is market-wide and stays locked from the
raise to COMMIT (what makes ``changed_since`` gapless), so nothing slow may
follow it. A spot writer, which also raises ``mkt-spot``, raises this one
first and ``mkt-spot`` after it as its very last statement — always in that
order: every transaction takes this counter before the spot counter, so two
writers never each hold one and wait for the other.

``tests/test_book_inputs_raised_by_every_writer.py`` scans the service:
every function that writes a table an ask is read from raises through this
helper after its last write, or is only ever called by one that does.

A leaf: models and the platform only, so every writer can import it.

Usage:
    async with db.transaction():
        ...                                              # the write
        await book_inputs_moved(db, listings=(listing.id,))   # last
"""

from collections.abc import Collection

from hyperdjango.database import Database
from hyperdjango.generations import KeyedGenerationWatch

BOOK_INPUTS_RECHECK_SECONDS = 1.0
"""How often the book job's backstop asks which models' inputs moved when
no notification woke it (the LISTEN wake is the fast path)."""

BOOK_INPUTS = KeyedGenerationWatch(
    "mkt-book-inputs", recheck_seconds=BOOK_INPUTS_RECHECK_SECONDS
)
"""Raised per catalog model by every writer that can move an ask — read only
through :meth:`~hyperdjango.generations.KeyedGenerationWatch.changed_since`
by the book job, which keeps its own position (``adopt=False``: nothing
reads the watch's process table)."""

EVERY_MODEL = 0
"""The key of a write whose reach is every model (catalog ids start at 1)."""

BOOK_INPUTS_CHANNEL = "mkt_book_inputs"
"""The PostgreSQL channel a raise notifies at COMMIT — the book job's wake."""


class BookInputsOutsideTransaction(RuntimeError):
    """The raise was asked for with no transaction open: it would commit
    apart from the write it announces."""


_MODELS_SQL = (
    "SELECT DISTINCT model_id FROM mkt_listings "
    "WHERE id = ANY($1::int[]) OR provider_id = ANY($2::int[]) "
    "OR id IN (SELECT listing_id FROM mkt_offers WHERE id = ANY($3::int[])) "
    "OR id IN (SELECT listing_id FROM mkt_deployments WHERE id = ANY($4::int[]))"
)


async def book_inputs_moved(
    db: Database,
    *,
    models: Collection[int] = (),
    offers: Collection[int] = (),
    listings: Collection[int] = (),
    providers: Collection[int] = (),
    deployments: Collection[int] = (),
    every_model: bool = False,
) -> tuple[int, ...]:
    """In the writer's open transaction, as its LAST statement: announce
    that the asks of the models touched may have moved (module docstring).
    The keys raised, ascending (``(0,)`` for :data:`EVERY_MODEL`)."""
    if not db.in_transaction():
        raise BookInputsOutsideTransaction(
            "book_inputs_moved runs inside the writer's transaction, as its "
            "last statement"
        )
    keys: set[int] = set(models)
    if every_model:
        keys = {EVERY_MODEL}
    elif offers or listings or providers or deployments:
        rows = await db.query(
            _MODELS_SQL,
            sorted(set(listings)),
            sorted(set(providers)),
            sorted(set(offers)),
            sorted(set(deployments)),
        )
        keys.update(int(row["model_id"]) for row in rows)
    if not keys:
        return ()
    await db.execute("SELECT pg_notify($1, $2)", BOOK_INPUTS_CHANNEL, "")
    raised = tuple(sorted(keys))
    for key in raised:
        await BOOK_INPUTS.raise_in(db, key, adopt=False)
    return raised
