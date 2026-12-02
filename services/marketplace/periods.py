"""Settlement periods: which period a line is posted in, decided once, under a lock.

The marketplace's books close by the platform's calendar month in UTC
(:data:`PERIOD_TILING`), one book per currency. Every writer of a line — the
rater, a reservation's bill, a settlement posting — asks :func:`posting_period`
inside its own transaction, and gets the month it is writing in, or — when
that month is already closed — the first month after the last closed one. The
answer is stored on the line (``period_start``) and never recomputed from a
timestamp, so:

* a line is in exactly one period, whatever clock stamped it;
* a correction written after a period closed lands in a later period — the
  closed period's statements never see it and are never edited;
* no line straddles a close: a writer takes the currency's period key SHARED
  (:func:`hyperdjango.locks.locked_key`), the close takes it EXCLUSIVELY, so
  the close waits for every writer that already read the open period to
  commit, and every writer after it reads the period as closed.

A period's dispute window — the time a customer or a provider may still open
an issue about what that period stated — ends when the NEXT period closes
(:func:`window_closed`).

Usage:
    async with db.transaction():
        period = await posting_period("USD", db)   # the lock is held to COMMIT
"""

from datetime import UTC, date, datetime, timedelta

from hyperdjango.accrual import CalendarMonth
from hyperdjango.clock import utc_now
from hyperdjango.conf import SettingDefinition, get_setting, register_setting
from hyperdjango.database import STATEMENT_TIMEOUT_MAX_MS, Database
from hyperdjango.digits import ascii_digits
from hyperdjango.locks import locked_key
from services.marketplace.models import SettlementPeriod

PERIOD_TILING = CalendarMonth(zone="UTC")
"""The settlement calendar: civil months in UTC. A provider's own zone does
not split the books — every party's statement for a period covers the same
lines."""

_ONE_MICROSECOND = timedelta(microseconds=1)

PERIOD_LOCK = "mkt_settlement_period"
"""The name a currency's book is locked under: shared by every writer of a
line, exclusive for the close."""

CLOSE_STATEMENT_TIMEOUT = "MARKETPLACE_CLOSE_STATEMENT_TIMEOUT"
"""The setting that bounds each statement of a period close, in seconds.

The close holds the book's key exclusively, so while it runs every rater,
reservation bill and issue credit in the currency waits in
:func:`posting_period`, each holding a connection. The bound is on every
statement of the close's transaction — the wait for the key included — so a
close stuck behind a writer, or a GROUP BY that has outgrown the month, is
cancelled (:class:`~hyperdjango.db.pgzig_connection.QueryCanceled`, 503),
rolls back and releases the writers, instead of holding them for as long as
it runs. Set ``HYPER_MARKETPLACE_CLOSE_STATEMENT_TIMEOUT``."""

register_setting(
    SettingDefinition(
        name=CLOSE_STATEMENT_TIMEOUT,
        type=float,
        default=120.0,
        min_value=0.001,
        max_value=STATEMENT_TIMEOUT_MAX_MS / 1000,
        description="seconds each statement of a settlement period close may run",
    )
)


def close_statement_timeout() -> float:
    """The bound, in seconds, on each statement of a period close."""
    return float(get_setting(CLOSE_STATEMENT_TIMEOUT))


def period_of(at: datetime) -> date:
    """The first day of the settlement period containing ``at``."""
    return PERIOD_TILING.window_containing(at).start.date()


def following(period: date) -> date:
    """The first day of the period after ``period``."""
    return PERIOD_TILING.window_containing(_instant(period)).end.date()


def preceding(period: date) -> date:
    """The first day of the period before ``period``."""
    start = PERIOD_TILING.window_containing(_instant(period)).start
    return PERIOD_TILING.window_containing(start - _ONE_MICROSECOND).start.date()


def period_begins(period: date) -> datetime:
    """The instant ``period`` begins."""
    return PERIOD_TILING.window_containing(_instant(period)).start


def period_end(period: date) -> datetime:
    """The instant ``period`` ends (the next one begins)."""
    return PERIOD_TILING.window_containing(_instant(period)).end


def period_label(period: date) -> str:
    """``2026-09`` for September 2026 — how a period is named in keys and
    over HTTP."""
    return f"{period.year:04d}-{period.month:02d}"


def parse_period(label: str) -> date:
    """A ``YYYY-MM`` label as its period's first day; ValueError otherwise."""
    year, sep, month = label.partition("-")
    if not (sep and len(year) == 4 and len(month) == 2):
        raise ValueError(f"a period is named YYYY-MM, got {label[:20]!r}")
    if not (ascii_digits(year) and ascii_digits(month)):
        raise ValueError(f"a period is named YYYY-MM, got {label[:20]!r}")
    return date(int(year), int(month), 1)


async def last_closed(currency: str, db: Database) -> SettlementPeriod | None:
    """The latest closed period of ``currency``'s book, if any."""
    return (
        await SettlementPeriod.objects.using(db)
        .filter(currency=currency)
        .order_by("-period_start")
        .first()
    )


async def posting_period(currency: str, db: Database) -> date:
    """The period a line of ``currency`` written now is posted in, with the
    book's key held SHARED until the caller's transaction ends (module
    docstring): the month of now, or the month after the last closed one
    when that is later."""
    await locked_key(db, PERIOD_LOCK, currency, shared=True)
    month = period_of(utc_now())
    closed = await last_closed(currency, db)
    if closed is not None and closed.period_end > month:
        return closed.period_end
    return month


async def is_closed(currency: str, period: date, db: Database) -> bool:
    """Whether ``currency``'s ``period`` has been closed."""
    return await (
        SettlementPeriod.objects.using(db)
        .filter(currency=currency, period_start=period)
        .exists()
    )


async def window_closed(currency: str, period: date, db: Database) -> bool:
    """Whether ``period``'s dispute window has ended: the period after it has
    closed, so what ``period`` stated has been carried through a full period
    of statements and its reserve can be released."""
    return await is_closed(currency, following(period), db)


def _instant(period: date) -> datetime:
    """Noon UTC on ``period``'s first day — an instant inside it."""
    return datetime(period.year, period.month, period.day, 12, tzinfo=UTC)
