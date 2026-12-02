"""The order book's ``hyper doctor`` checks (category ``marketplace``).

Every one answers from the database, so it holds wherever the doctor runs:

``marketplace.book_fold_lag``      WARN when a writer raised a model's book
                                   inputs (``mkt-book-inputs``) more than
                                   :data:`FOLD_LAG_WARN` ago and the job has
                                   not folded past it (its feed,
                                   :class:`~services.marketplace.models.BookFeed`),
                                   FAIL past :data:`FOLD_LAG_FAIL` — every
                                   book of that model is that far behind.
                                   WARN when offers are on sale and the job has
                                   never run (no feed).
``marketplace.book_snapshot_age``  WARN when an instrument's recorded next
                                   change with no write (a tick's expiry, a
                                   window, an offer's end, a term's end) passed
                                   more than :data:`CLOCK_LAG_WARN` ago and it
                                   was not stepped, FAIL past
                                   :data:`CLOCK_LAG_FAIL` — its book shows an
                                   ask that is gone or misses one that came.
``marketplace.book_bid_expiry``    FAIL when any bid event the job writes
                                   from a judgement (a cross, a suspension,
                                   a resumption — each announced to the
                                   bid's organization) was recorded at or
                                   after the bid's ``valid_until``: must be
                                   zero.
``marketplace.book_bids_suspended`` how many resting bids are open and how
                                   many suspended (a fold of their caps
                                   refused them after entry) — reported,
                                   never a failure: a lowered ceiling
                                   suspends bids on purpose.
``marketplace.book_bids_unjudged`` WARN / FAIL (the clock's bounds) when a
                                   resting bid of a book that is not halted
                                   has waited that long for its first
                                   judgement — the step skips a group whose
                                   judgement raised
                                   (``book_judge_skipped_total``) and the
                                   bid's organization is never told anything
                                   of it.
``marketplace.book_firm_holds``    FAIL when a FIRM bid rests with no open
                                   credit hold, or its hold is open after it
                                   was cancelled or filled — the hold is taken
                                   with the bid and ended exactly once; WARN /
                                   FAIL (the clock's bounds) for a hold still
                                   open past its bid's ``valid_until`` (the
                                   book's step that sees the bid expired
                                   releases it).
``marketplace.book_bid_churn``     WARN naming the organizations that, over
                                   the last hour, pulled at least
                                   ``MARKETPLACE_BOOK_CHURN_MIN_CANCELS`` of
                                   their own bids — cancelled them, or let
                                   them expire, without their ever crossing
                                   or filling (a platform's or an operator's
                                   cancel is not the organization's) — and
                                   more than ``MARKETPLACE_BOOK_CHURN_RATIO``
                                   per bid of theirs that crossed or filled:
                                   the layering signal (bids placed to be
                                   seen, pulled before they trade), for the
                                   operator to read; nothing is done
                                   automatically.
``marketplace.book_fill_refused``  WARN naming the resting FIRM bids whose
                                   fill the sale refused at least
                                   ``MARKETPLACE_BOOK_FILL_REFUSED_WARN``
                                   steps (the book moved under the plan each
                                   time: a line the judge keeps and the sale
                                   refuses), with the last refusal's name.
``marketplace.book_watch_held_overdue`` WARN/FAIL (the clock's bounds) when a
                                   market-watch notice held by its interval
                                   came due and was not sent — its book's clock
                                   should have stepped it.
``marketplace.book_watch_principal`` WARN when a live watch's principal no
                                   longer stands (a lifecycle signal was
                                   missed; the step ends it at its next notice).
``marketplace.book_watch_ledger``  WARN when the stream ledger holds notices
                                   past twice their retention (the sweep is
                                   not running), or when an organization
                                   offered more stream notices in a minute
                                   than its budget within the hour (the rest
                                   were not written; its stream was sent
                                   ``backlog``).
"""

from datetime import datetime, timedelta

from hyperdjango.clock import utc_now
from hyperdjango.conf import SettingDefinition, get_setting, register_setting
from hyperdjango.database import Database
from hyperdjango.doctor import CheckResult, CheckStatus, DoctorContext
from services.marketplace.book import FEED_NAME, FIRM_HOLD_PREFIX, PLATFORM_ACTOR
from services.marketplace.book_inputs import BOOK_INPUTS
from services.marketplace.book_terms import Principal, principal_standing
from services.marketplace.book_watch import WATCH_NOTICES_PER_MINUTE, flooded_orgs
from services.marketplace.checks import DOCTOR_CATEGORY, check_result, on_database
from services.marketplace.models import (
    JUDGED_BID_EVENT_KINDS,
    RESTING_BID_STATES,
    WATCH_NOTICE_KEEP,
    BidKind,
    BidStanding,
    BidState,
    BookEvent,
    BookEventKind,
    BookFeed,
    BookHalt,
    CreditHold,
    MarketWatch,
    OfferIndex,
    RestingBid,
)

_RESTING_VALUES = frozenset(s.value for s in RESTING_BID_STATES)

FOLD_LAG_WARN = timedelta(seconds=30)
FOLD_LAG_FAIL = timedelta(minutes=5)
CLOCK_LAG_WARN = timedelta(seconds=30)
CLOCK_LAG_FAIL = timedelta(minutes=5)

_OLDEST_UNFOLDED_SQL = (
    "SELECT min(updated_at) FROM hyper_auth_generations "
    "WHERE left(name, $1) = $2 AND seq > $3"
)


def _status(lag: timedelta, warn: timedelta, fail: timedelta) -> CheckStatus:
    if lag > fail:
        return CheckStatus.FAIL
    if lag > warn:
        return CheckStatus.WARN
    return CheckStatus.PASS


async def read_fold_lag(db: Database) -> CheckResult:
    feed = await BookFeed.objects.using(db).filter(name=FEED_NAME).first()
    if feed is None:
        on_sale = await OfferIndex.objects.using(db).count()
        return check_result(
            "book_fold_lag",
            CheckStatus.WARN if on_sale else CheckStatus.PASS,
            "the order book's job has never run"
            + (f" and {on_sale} offer(s) are indexed" if on_sale else ""),
            hint="Every serving process runs it (services.marketplace.book."
            "install_book); a cold start computes every book.",
        )
    prefix = f"{BOOK_INPUTS.name}:"
    oldest: datetime | None = await db.query_val(
        _OLDEST_UNFOLDED_SQL, len(prefix), prefix, feed.seen
    )
    if oldest is None:
        return check_result(
            "book_fold_lag",
            CheckStatus.PASS,
            "every raise of the book's inputs is folded",
            metric_value="0",
        )
    now: datetime = await db.query_val("SELECT clock_timestamp()")
    lag = now - oldest
    return check_result(
        "book_fold_lag",
        _status(lag, FOLD_LAG_WARN, FOLD_LAG_FAIL),
        f"the oldest unfolded raise of the book's inputs is "
        f"{int(lag.total_seconds())} s old",
        hint="The book job wakes on LISTEN and polls every second: a lag "
        "means no serving process runs it, or its passes fail "
        "(hyperdjango_marketplace_book_run_failures_total).",
        metric_value=str(int(lag.total_seconds())),
    )


async def read_snapshot_age(db: Database) -> CheckResult:
    # A book's next change is on the platform's clock, the one the job steps
    # it by (services.marketplace.book, "The clock").
    now = utc_now()
    overdue: datetime | None = await db.query_val(
        "SELECT min(next_change_at) FROM mkt_book_snapshots WHERE next_change_at <= $1",
        now,
    )
    if overdue is None:
        return check_result(
            "book_snapshot_age",
            CheckStatus.PASS,
            "no book has a clock transition overdue",
            metric_value="0",
        )
    lag = now - overdue
    return check_result(
        "book_snapshot_age",
        _status(lag, CLOCK_LAG_WARN, CLOCK_LAG_FAIL),
        f"a book's change with no write came {int(lag.total_seconds())} s ago "
        "and was not stepped",
        hint="The job sleeps until the earliest next change of any book; a "
        "lag means it is not running.",
        metric_value=str(int(lag.total_seconds())),
    )


_JUDGED_AFTER_EXPIRY_SQL = (
    "SELECT count(*) FROM mkt_book_events e "
    "JOIN mkt_resting_bids b ON b.id = e.bid_id "
    "WHERE e.kind = ANY($1::text[]) AND e.at >= b.valid_until"
)

_RESTING_SQL = (
    "SELECT state, count(*) AS n FROM mkt_bid_states "
    "WHERE state = ANY($1::text[]) AND valid_until > $2 GROUP BY state"
)


CHURN_MIN_CANCELS = "MARKETPLACE_BOOK_CHURN_MIN_CANCELS"
"""The setting: the fewest own cancellations in an hour the churn signal
reads an organization at."""
CHURN_RATIO = "MARKETPLACE_BOOK_CHURN_RATIO"
"""The setting: own cancellations per crossed or filled bid past which the
churn signal names an organization."""
CHURN_WINDOW = timedelta(hours=1)
OPERATOR_ACTOR_PREFIX = "operator:"
"""How the operator's cancels name their actor (book_operator.operator_actor)."""
CHURN_SHOWN = 10

register_setting(
    SettingDefinition(
        name=CHURN_MIN_CANCELS,
        type=int,
        default=20,
        min_value=1,
        max_value=1_000_000,
        description="own bid cancellations in an hour before the book's churn "
        "signal reads an organization",
    )
)
register_setting(
    SettingDefinition(
        name=CHURN_RATIO,
        type=int,
        default=10,
        min_value=1,
        max_value=1_000_000,
        description="own bid cancellations per crossed or filled bid past which "
        "the book's churn signal names an organization",
    )
)

_FIRM_HOLDS_SQL = (
    "SELECT b.uid, s.state, s.valid_until, h.id AS hold_id "
    f"FROM {RestingBid._meta.table} b "
    f"JOIN {BidStanding._meta.table} s ON s.bid_id = b.id "
    f"LEFT JOIN {CreditHold._meta.table} h ON h.ref = $1 || b.uid "
    "AND h.valid_from <= $2 AND (h.valid_until IS NULL OR h.valid_until > $2) "
    "WHERE b.kind = $3 AND ("
    "(h.id IS NULL AND s.state = ANY($4::text[]) AND s.valid_until > $2) "
    "OR (h.id IS NOT NULL AND NOT (s.state = ANY($4::text[]) AND s.valid_until > $2))"
    ") ORDER BY s.valid_until LIMIT $5"
)

_CHURN_SQL = (
    # Pulled: a bid that left resting in the window without ever crossing
    # or filling — cancelled by its organization (never the platform's or
    # an operator's cancel), or left to expire.
    "WITH pulled AS ("
    f"SELECT s.org_id, s.bid_id FROM {BidStanding._meta.table} s "
    "WHERE ((s.state = $3 AND s.closed_at > $1 AND s.actor <> $4 "
    "AND left(s.actor, length($5)) <> $5) "
    "OR (s.state = ANY($6::text[]) AND s.valid_until > $1 "
    "AND s.valid_until <= $2)) "
    f"AND NOT EXISTS (SELECT 1 FROM {BookEvent._meta.table} e "
    "WHERE e.bid_id = s.bid_id AND e.kind = ANY($7::text[]))"
    "), traded AS ("
    "SELECT s.org_id, count(DISTINCT e.bid_id) AS n "
    f"FROM {BookEvent._meta.table} e "
    f"JOIN {BidStanding._meta.table} s ON s.bid_id = e.bid_id "
    "WHERE e.at > $1 AND e.kind = ANY($7::text[]) GROUP BY s.org_id"
    ") "
    "SELECT p.org_id, count(*) AS cancels, coalesce(max(t.n), 0) AS traded "
    "FROM pulled p LEFT JOIN traded t ON t.org_id = p.org_id "
    "GROUP BY p.org_id HAVING count(*) >= $8 "
    "ORDER BY cancels DESC, p.org_id LIMIT $9"
)


_UNJUDGED_SQL = (
    "SELECT min(b.valid_from) AS oldest, count(*) AS n "
    f"FROM {BidStanding._meta.table} s "
    f"JOIN {RestingBid._meta.table} b ON b.id = s.bid_id "
    "WHERE s.judged_at IS NULL AND s.state = ANY($1::text[]) "
    "AND s.valid_until > $2 AND NOT EXISTS ("
    f"SELECT 1 FROM {BookHalt._meta.table} h WHERE h.instrument_id = s.instrument_id "
    "AND h.valid_from <= $2 AND (h.valid_until IS NULL OR h.valid_until > $2))"
)


async def read_bids_unjudged(db: Database) -> CheckResult:
    now: datetime = await db.query_val("SELECT clock_timestamp()")
    row = await db.query_one(
        _UNJUDGED_SQL, sorted(s.value for s in RESTING_BID_STATES), now
    )
    oldest = None if row is None else row["oldest"]
    if oldest is None:
        return check_result(
            "book_bids_unjudged",
            CheckStatus.PASS,
            "every resting bid has been judged",
            metric_value="0",
        )
    lag = now - oldest
    return check_result(
        "book_bids_unjudged",
        _status(lag, CLOCK_LAG_WARN, CLOCK_LAG_FAIL),
        f"{row['n']} resting bid(s) not yet judged, the oldest placed "
        f"{int(lag.total_seconds())} s ago",
        hint="The book job judges a new bid at its next step; one left "
        "unjudged is in a group whose judgement raised "
        "(hyperdjango_marketplace_book_judge_skipped_total and the job's log "
        "name the exception), or its book is not being stepped "
        "(book_snapshot_age).",
        metric_value=str(row["n"]),
    )


async def read_firm_holds(db: Database) -> CheckResult:
    now: datetime = await db.query_val("SELECT clock_timestamp()")
    rows = await db.query(
        _FIRM_HOLDS_SQL,
        FIRM_HOLD_PREFIX,
        now,
        BidKind.FIRM.value,
        sorted(s.value for s in RESTING_BID_STATES),
        CHURN_SHOWN + 1,
    )
    unheld = [r for r in rows if r["hold_id"] is None]
    ended = [
        r
        for r in rows
        if r["hold_id"] is not None and str(r["state"]) not in _RESTING_VALUES
    ]
    expired = [
        r
        for r in rows
        if r["hold_id"] is not None and str(r["state"]) in _RESTING_VALUES
    ]
    if unheld or ended:
        named = [f"bid {r['uid']} rests with no open hold" for r in unheld] + [
            f"bid {r['uid']} is {r['state']} and its hold is open" for r in ended
        ]
        return check_result(
            "book_firm_holds",
            CheckStatus.FAIL,
            f"{len(unheld)} FIRM bid(s) rest with no credit hold, {len(ended)} "
            "ended with their hold open",
            detail="; ".join(named[:CHURN_SHOWN]),
            hint="A FIRM bid's hold is taken with it and ended exactly once "
            "(services.marketplace.book_bids): a finding was written around "
            "the verbs. Release an orphaned hold with credit.release.",
            metric_value=str(len(unheld) + len(ended)),
        )
    if expired:
        lag = now - min(r["valid_until"] for r in expired)
        return check_result(
            "book_firm_holds",
            _status(lag, CLOCK_LAG_WARN, CLOCK_LAG_FAIL),
            f"{len(expired)} expired FIRM bid(s) still hold credit, the oldest "
            f"{int(lag.total_seconds())} s past its valid_until",
            hint="The book's step that sees a FIRM bid expired releases its "
            "hold; a lag means its book was not stepped (book_snapshot_age).",
            metric_value=str(len(expired)),
        )
    return check_result(
        "book_firm_holds",
        CheckStatus.PASS,
        "every FIRM bid's credit hold is open exactly while the bid rests",
        metric_value="0",
    )


async def read_bid_churn(db: Database) -> CheckResult:
    now: datetime = await db.query_val("SELECT clock_timestamp()")
    ratio = int(get_setting(CHURN_RATIO))
    rows = await db.query(
        _CHURN_SQL,
        now - CHURN_WINDOW,
        now,
        BidState.CANCELLED.value,
        PLATFORM_ACTOR,
        OPERATOR_ACTOR_PREFIX,
        sorted(s.value for s in RESTING_BID_STATES),
        [BookEventKind.BID_CROSSED.value, BookEventKind.BID_FILLED.value],
        int(get_setting(CHURN_MIN_CANCELS)),
        CHURN_SHOWN,
    )
    churning = [
        (int(r["org_id"]), int(r["cancels"]), int(r["traded"]))
        for r in rows
        if int(r["cancels"]) > ratio * int(r["traded"])
    ]
    if churning:
        return check_result(
            "book_bid_churn",
            CheckStatus.WARN,
            f"{len(churning)} organization(s) cancelled more than {ratio} of "
            "their own bids per bid that crossed or filled over the last hour",
            detail="; ".join(
                f"org {org}: {cancels} cancelled, {traded} crossed or filled"
                for org, cancels, traded in churning
            ),
            hint="Layering: bids placed to be seen and pulled before they "
            "trade. Bid depth is banded and cadenced, so the payoff is small; "
            "read the organization's bids (GET /api/operator/book/bids) before "
            "acting.",
            metric_value=str(len(churning)),
        )
    return check_result(
        "book_bid_churn",
        CheckStatus.PASS,
        "no organization cancels its bids out of proportion to its trades",
        metric_value="0",
    )


_HELD_OVERDUE_SQL = (
    "SELECT min(s.next_allowed_at) FROM mkt_watch_states s "
    "JOIN mkt_market_watches w ON w.id = s.watch_id "
    "WHERE s.pending AND w.ended_at IS NULL AND s.next_allowed_at <= $1"
)


FILL_REFUSED_WARN = "MARKETPLACE_BOOK_FILL_REFUSED_WARN"
"""The setting: how many refused fills of one resting bid the doctor names."""
FILL_REFUSED_SHOWN = 10

register_setting(
    SettingDefinition(
        name=FILL_REFUSED_WARN,
        type=int,
        default=10,
        min_value=1,
        max_value=1_000_000,
        description="refused fills of one resting FIRM bid before the doctor names it",
    )
)

_FILL_REFUSED_SQL = (
    "SELECT b.uid, s.org_id, s.fill_refusals, s.fill_refused, "
    "count(*) OVER () AS n "
    f"FROM {BidStanding._meta.table} s "
    f"JOIN {RestingBid._meta.table} b ON b.id = s.bid_id "
    "WHERE s.state = ANY($1::text[]) AND s.valid_until > $2 "
    "AND s.fill_refusals >= $3 "
    "ORDER BY s.fill_refusals DESC, s.bid_id LIMIT $4"
)


async def read_fill_refused(db: Database) -> CheckResult:
    now: datetime = await db.query_val("SELECT clock_timestamp()")
    least = int(get_setting(FILL_REFUSED_WARN))
    rows = await db.query(
        _FILL_REFUSED_SQL, sorted(_RESTING_VALUES), now, least, FILL_REFUSED_SHOWN
    )
    if not rows:
        return check_result(
            "book_fill_refused",
            CheckStatus.PASS,
            f"no resting bid's fill was refused {least} times",
            metric_value="0",
        )
    n = int(rows[0]["n"])
    return check_result(
        "book_fill_refused",
        CheckStatus.WARN,
        f"{n} resting FIRM bid(s) crossed and were refused by the sale at "
        f"least {least} times",
        detail="; ".join(
            f"bid {r['uid']} (org {r['org_id']}): {r['fill_refusals']} refused, "
            f"last {r['fill_refused']}"
            for r in rows
        ),
        hint="The judge keeps a line the sale refuses every time "
        "(hyperdjango_marketplace_book_fill_refused_total by reason): read "
        "the offer's terms against capacity.seat_sale_terms, or the "
        "deployment's capacity.",
        metric_value=str(n),
    )


async def read_bid_expiry(db: Database) -> CheckResult:
    judged = sorted(k.value for k in JUDGED_BID_EVENT_KINDS)
    late: int = await db.query_val(_JUDGED_AFTER_EXPIRY_SQL, judged)
    if late:
        return check_result(
            "book_bid_expiry",
            CheckStatus.FAIL,
            f"{late} bid event(s) — a cross, a suspension or a resumption, each "
            "announced — were recorded at or after the bid's valid_until",
            hint="A bid's expiry is derived from valid_until: the job judges only "
            "bids in force at its instant. A late one is a defect of the job.",
            metric_value=str(late),
        )
    return check_result(
        "book_bid_expiry",
        CheckStatus.PASS,
        "no bid was judged or announced after its valid_until",
        metric_value="0",
    )


async def read_bids_resting(db: Database) -> CheckResult:
    now: datetime = await db.query_val("SELECT clock_timestamp()")
    rows = await db.query(
        _RESTING_SQL, sorted(s.value for s in RESTING_BID_STATES), now
    )
    counts = {str(row["state"]): int(row["n"]) for row in rows}
    suspended = counts.get(BidState.SUSPENDED.value, 0)
    resting = counts.get(BidState.OPEN.value, 0)
    return check_result(
        "book_bids_suspended",
        CheckStatus.PASS,
        f"{resting} bid(s) open, {suspended} suspended (a fold of their caps "
        "refused them after entry: they never cross until one allows them)",
        metric_value=str(suspended),
    )


async def read_watch_held_overdue(db: Database) -> CheckResult:
    now: datetime = await db.query_val("SELECT clock_timestamp()")
    overdue: datetime | None = await db.query_val(_HELD_OVERDUE_SQL, now)
    if overdue is None:
        return check_result(
            "book_watch_held_overdue",
            CheckStatus.PASS,
            "no market-watch notice held by its interval is overdue",
            metric_value="0",
        )
    lag = now - overdue
    return check_result(
        "book_watch_held_overdue",
        _status(lag, CLOCK_LAG_WARN, CLOCK_LAG_FAIL),
        f"a market-watch notice held by its interval came due "
        f"{int(lag.total_seconds())} s ago and was not sent",
        hint="A held notice's due instant is one of its book's clock instants; "
        "a lag means the book job is not stepping (see book_snapshot_age).",
        metric_value=str(int(lag.total_seconds())),
    )


async def read_watch_principal(db: Database) -> CheckResult:
    live = await MarketWatch.objects.using(db).filter(ended_at__isnull=True).all()
    now: datetime = await db.query_val("SELECT clock_timestamp()")
    found = await principal_standing(
        {Principal(w.org_id, w.user_id, w.key_id) for w in live},
        now,
        db,
        buying=False,
    )
    doomed = [
        w for w in live if Principal(w.org_id, w.user_id, w.key_id) in found.reasons
    ]
    if not doomed:
        return check_result(
            "book_watch_principal",
            CheckStatus.PASS,
            f"every live market watch ({len(live)}) has a principal that stands",
            metric_value="0",
        )
    return check_result(
        "book_watch_principal",
        CheckStatus.WARN,
        f"{len(doomed)} live market watch(es) whose principal no longer stands "
        "(a lifecycle signal was missed)",
        hint="The book step ends each at its next notice; "
        "book_watch.settle_watches(org_id) ends them now.",
        metric_value=str(len(doomed)),
    )


async def read_watch_ledger(db: Database) -> CheckResult:
    """Both of the ledger's troubles, each reported whatever the other
    shows: notices past twice their retention (the sweep is not running),
    and organizations that ran past their notice budget within the hour."""
    now: datetime = await db.query_val("SELECT clock_timestamp()")
    stale: int = await db.query_val(
        "SELECT count(*) FROM mkt_watch_notices WHERE created_at < $1",
        now - 2 * WATCH_NOTICE_KEEP,
    )
    budget = int(get_setting(WATCH_NOTICES_PER_MINUTE))
    flooded = await flooded_orgs(now - timedelta(hours=1), db)
    troubles: list[str] = []
    hints: list[str] = []
    if stale:
        troubles.append(f"{stale} stream notice(s) older than twice their retention")
        hints.append(
            "The retention sweep keeps mkt_watch_notices to WATCH_NOTICE_KEEP; "
            "rows past it mean it is not running."
        )
    if flooded:
        troubles.append(
            f"{flooded} organization(s) offered more than {budget} stream "
            f"notices in a minute within the hour (the rest were not written; "
            f"their streams were sent backlog)"
        )
        hints.append(
            "Their watches fire faster than a stream can carry: raise "
            "min_interval_seconds, narrow the watches, or raise "
            "MARKETPLACE_BOOK_WATCH_NOTICES_PER_MINUTE."
        )
    if troubles:
        return check_result(
            "book_watch_ledger",
            CheckStatus.WARN,
            "; ".join(troubles),
            hint=" ".join(hints),
            metric_value=str(stale + flooded),
        )
    return check_result(
        "book_watch_ledger",
        CheckStatus.PASS,
        "the stream ledger holds no notice past its retention, and no "
        "organization ran past its notice budget within the hour",
        metric_value="0",
    )


def book_fold_lag(ctx: DoctorContext) -> list[CheckResult]:
    return on_database(ctx, "book_fold_lag", read_fold_lag)


def book_snapshot_age(ctx: DoctorContext) -> list[CheckResult]:
    return on_database(ctx, "book_snapshot_age", read_snapshot_age)


def book_bid_expiry(ctx: DoctorContext) -> list[CheckResult]:
    return on_database(ctx, "book_bid_expiry", read_bid_expiry)


def book_bids_suspended(ctx: DoctorContext) -> list[CheckResult]:
    return on_database(ctx, "book_bids_suspended", read_bids_resting)


def book_bids_unjudged(ctx: DoctorContext) -> list[CheckResult]:
    return on_database(ctx, "book_bids_unjudged", read_bids_unjudged)


def book_firm_holds(ctx: DoctorContext) -> list[CheckResult]:
    return on_database(ctx, "book_firm_holds", read_firm_holds)


def book_bid_churn(ctx: DoctorContext) -> list[CheckResult]:
    return on_database(ctx, "book_bid_churn", read_bid_churn)


def book_fill_refused(ctx: DoctorContext) -> list[CheckResult]:
    return on_database(ctx, "book_fill_refused", read_fill_refused)


def book_watch_held_overdue(ctx: DoctorContext) -> list[CheckResult]:
    return on_database(ctx, "book_watch_held_overdue", read_watch_held_overdue)


def book_watch_principal(ctx: DoctorContext) -> list[CheckResult]:
    return on_database(ctx, "book_watch_principal", read_watch_principal)


def book_watch_ledger(ctx: DoctorContext) -> list[CheckResult]:
    return on_database(ctx, "book_watch_ledger", read_watch_ledger)


BOOK_CHECKS = (
    ("book_fold_lag", book_fold_lag),
    ("book_snapshot_age", book_snapshot_age),
    ("book_bid_expiry", book_bid_expiry),
    ("book_bids_suspended", book_bids_suspended),
    ("book_bids_unjudged", book_bids_unjudged),
    ("book_firm_holds", book_firm_holds),
    ("book_bid_churn", book_bid_churn),
    ("book_fill_refused", book_fill_refused),
    ("book_watch_held_overdue", book_watch_held_overdue),
    ("book_watch_principal", book_watch_principal),
    ("book_watch_ledger", book_watch_ledger),
)


def install_book_checks(app) -> None:
    """Register the book's checks on ``app`` (category ``marketplace``)."""
    for name, check in BOOK_CHECKS:
        app.doctor_check(DOCTOR_CATEGORY, name)(check)
