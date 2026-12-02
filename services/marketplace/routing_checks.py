"""The router's ``hyper doctor`` checks (category ``marketplace``).

Registered on the service's application beside the service's other checks
(:mod:`services.marketplace.checks`, whose helpers run each on a connection of
its own and SKIP when the run has no database):

``marketplace.deployment_policy_missing`` WARN when offers on sale are served
                                 by deployments that promise nothing (no
                                 policy in force): every request naming a
                                 data-policy constraint skips them
                                 (``attributes_unknown``).
``marketplace.attestation_expiring`` WARN when a policy in force still claims
                                 verified attributes past its
                                 ``attested_until`` — the lapse sweep
                                 (every minute) has not re-indexed it, so a
                                 policy requiring attestation still routes
                                 there; PASS naming the policies whose
                                 verified claims lapse within
                                 :data:`ATTESTATION_NOTICE` (the doctor has no
                                 informational status — the finding is the
                                 detail of a pass).
``marketplace.perf_board_stale`` WARN when the perf board cannot be kept
                                 fresh: the doctor builds it from the
                                 database as every process does (a read the
                                 database refuses refuses them all), and any
                                 serving process recorded a failed refresh
                                 in the last :data:`BOARD_FAILURES_WINDOW`
                                 (:class:`~services.marketplace.models.WriterDrop`
                                 under ``marketplace.perf_board``) — or a
                                 scrape, when there is one, shows a board
                                 past its stale bound. A stale board routes
                                 on no performance: latency sorts by price,
                                 nothing is demoted, no circuit opens. PASS
                                 names the deployments measured and the
                                 newest cell's age.
``marketplace.routing_policy_excludes_all`` WARN naming the organizations
                                 whose own routing policy (the organization
                                 scope) leaves no offer on sale at all — or
                                 cannot be satisfied: every accept of theirs
                                 is refused.
``marketplace.route_refusal_ratio`` PASS naming the organizations more than
                                 :data:`REFUSAL_SHARE` of whose accepts in the
                                 last hour their policy refused (with at least
                                 :data:`REFUSAL_MIN_DECISIONS`) —
                                 informational to the operator.
``marketplace.route_decision_drops`` WARN when any serving process dropped
                                 route decisions from its buffered writer in
                                 the last :data:`DROPS_WINDOW` (the drop
                                 records every process writes,
                                 :class:`~services.marketplace.models.WriterDrop`)
                                 — the buffer's bound, or rows the model
                                 refused — explain has nothing for those
                                 requests (fallback never reads them: its
                                 route is frozen on the snapshot).
``marketplace.index_mask_beyond_registry`` FAIL when an offer index row's
                                 mask (in force, or the one its claims lapse
                                 to) carries a bit the COMMITTED attribute
                                 registry does not allocate: routing refuses
                                 to judge it (a 500) and the book's step skips
                                 its market watches until they agree.
``marketplace.spot_signals``     PASS naming the spot offers whose bait score
                                 or asks withdrawn before a fill passed their
                                 thresholds over the last hour, and the
                                 provider pairs whose asks moved together
                                 (:mod:`services.marketplace.spot_market`) —
                                 informational; the operator decides.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from fractions import Fraction

from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.db.pgzig_connection import DatabaseError
from hyperdjango.doctor import (
    CheckResult,
    CheckStatus,
    DoctorContext,
    ensure_scrape,
    series_value,
)
from hyperdjango.expressions import Count
from hyperdjango.timedeltas import DeltaStyle, delta_seconds, naturaldelta
from services.marketplace.attribute_bits import (
    committed_registry,
    decode_mask,
    row_mask,
    union_mask,
)
from services.marketplace.candidates import screen
from services.marketplace.checks import DOCTOR_CATEGORY, check_result, on_database
from services.marketplace.market import DEFAULT_CURRENCY, OFFER_SPAN
from services.marketplace.models import (
    DeploymentPolicy,
    OfferIndex,
    PolicyScope,
    RouteDecision,
    RouteOutcome,
    RoutingPolicy,
    WriterDrop,
)
from services.marketplace.perf_board import PERF_BOARD_LEDGER, STALE_AFTER, read_board
from services.marketplace.route_decisions import DECISION_MAX_PENDING, DECISIONS_LEDGER
from services.marketplace.routing import (
    RoutingPolicyRefused,
    routing_policy_for,
    stored,
)
from services.marketplace.spot_market import (
    SIGNAL_MAX_TICKS,
    Signals,
    SignalsTooLarge,
    read_signals,
)

SHOWN = 10
"""How many organizations, deployments or policies a finding names."""

ATTESTATION_NOTICE = timedelta(days=7)
"""How far ahead a lapsing attestation is named."""

REFUSAL_WINDOW = timedelta(hours=1)
REFUSAL_SHARE = Fraction(1, 5)
REFUSAL_MIN_DECISIONS = 20
"""An organization's policy refusals are named past this share of at least
this many decisions in the window."""

DROPS_WINDOW = timedelta(hours=24)

BOARD_FAILURES_WINDOW = timedelta(minutes=5)
"""How far back a recorded perf board refresh failure WARNs."""

POLICY_ORGS_CHECKED = 500
"""The most organizations with a policy of their own one run compiles."""

PERF_BOARD_AGE_SERIES = "hyperdjango_marketplace_perf_board_age_seconds"

REFUSED: frozenset[RouteOutcome] = frozenset(
    {RouteOutcome.REFUSED_POLICY, RouteOutcome.REFUSED_PRICE}
)
"""The outcomes a customer's own policy caused."""


# ── Pure verdicts ────────────────────────────────────────────────────────────


def evaluate_missing_policies(deployments: list[int]) -> CheckResult:
    """Deployments serving offers on sale with no promise in force."""
    if deployments:
        return check_result(
            "deployment_policy_missing",
            CheckStatus.WARN,
            f"{len(deployments)} deployment(s) serve offers on sale and promise "
            "nothing",
            detail="deployments " + ", ".join(str(d) for d in deployments[:SHOWN]),
            hint="Their providers declare a policy (PUT /api/provider/deployments/"
            "{id}/policy): until then every request naming a data-policy "
            "constraint skips them (attributes_unknown).",
            metric_value=str(len(deployments)),
        )
    return check_result(
        "deployment_policy_missing",
        CheckStatus.PASS,
        "every deployment serving an offer on sale declares a policy",
        metric_value="0",
    )


@dataclass(frozen=True, slots=True)
class Attested:
    """One policy in force claiming verified attributes, and until when."""

    policy_id: int
    deployment_id: int
    until: datetime


def evaluate_attestations(attested: list[Attested], now: datetime) -> CheckResult:
    """Policies in force past their ``attested_until`` (the sweep is behind)
    and the ones lapsing within :data:`ATTESTATION_NOTICE`."""
    lapsed = [a for a in attested if a.until <= now]
    soon = [a for a in attested if now < a.until <= now + ATTESTATION_NOTICE]

    def named(items: list[Attested]) -> str:
        return ", ".join(
            f"policy {a.policy_id} (deployment {a.deployment_id}) {a.until.isoformat()}"
            for a in items[:SHOWN]
        )

    if lapsed:
        return check_result(
            "attestation_expiring",
            CheckStatus.WARN,
            f"{len(lapsed)} deployment polic(ies) still claim verified "
            "attributes past their attested_until",
            detail=named(lapsed),
            hint="The lapse sweep (marketplace.attestation_lapse, every minute) "
            "re-attests them as self and rebuilds their listings; it is not "
            "running or not keeping up. Routing already reads them as lapsed "
            "(each index row carries its lapse instant); the policy ledger "
            "still shows them attested until the sweep runs.",
            metric_value=str(len(lapsed)),
        )
    days = ATTESTATION_NOTICE.days
    if soon:
        return check_result(
            "attestation_expiring",
            CheckStatus.PASS,
            f"{len(soon)} deployment polic(ies) have verified claims lapsing "
            f"within {days} days",
            detail=named(soon),
            hint="Informational: the operator renews an attestation "
            "(POST /api/operator/deployment-policies/{id}/attest) before it "
            "lapses, or its claims read as self from then on.",
            metric_value=str(len(soon)),
        )
    return check_result(
        "attestation_expiring",
        CheckStatus.PASS,
        f"no verified claim lapses within {days} days",
        metric_value="0",
    )


@dataclass(frozen=True, slots=True)
class BoardReading:
    """What the doctor read of the perf board: the error its own build met
    (empty: it built), the deployments measured and the newest cell's age in
    seconds (``None``: no cell in the window), the refresh failures the
    serving processes recorded in :data:`BOARD_FAILURES_WINDOW`, and a
    scraped board age (``None``: no scrape, or no such series)."""

    read_error: str
    deployments: int
    newest_cell_age: float | None
    failures: tuple[WriterDrop, ...]
    scraped_age: float | None


_STALE_HINT = (
    "The board is rebuilt every 15 s in every serving process from the "
    "analytics' market minute cells (marketplace.perf_board_refresh). Until "
    "it is rebuilt a process reads no performance — latency sorts by price, "
    "nothing is demoted, no circuit opens."
)


def evaluate_board(reading: BoardReading) -> CheckResult:
    """Whether the perf board can be kept fresh (module docstring)."""
    newest = (
        "no cell in the window"
        if reading.newest_cell_age is None
        else f"newest cell {int(reading.newest_cell_age)} s old"
    )
    scraped = (
        ""
        if reading.scraped_age is None
        else f"; the scraped server's board is {int(reading.scraped_age)} s old"
    )
    if reading.read_error:
        return check_result(
            "perf_board_stale",
            CheckStatus.WARN,
            "the perf board cannot be built from the database "
            f"({reading.read_error}): every process's refresh fails the same way",
            hint=_STALE_HINT,
        )
    if reading.failures:
        count = sum(drop.rows for drop in reading.failures)
        processes = sorted(
            {f"{drop.host}:{drop.pid} ({drop.error})" for drop in reading.failures}
        )
        window = int(BOARD_FAILURES_WINDOW.total_seconds() // 60)
        return check_result(
            "perf_board_stale",
            CheckStatus.WARN,
            f"{len(processes)} serving process(es) recorded {count} failed perf "
            f"board refresh(es) in the last {window} min",
            detail=", ".join(processes[:SHOWN]),
            hint=_STALE_HINT,
            metric_value=str(count),
        )
    age = reading.scraped_age
    if age is not None and (age < 0 or age > STALE_AFTER):
        what = "was never built" if age < 0 else f"is {int(age)} s old"
        return check_result(
            "perf_board_stale",
            CheckStatus.WARN,
            f"the scraped server's perf board {what} (stale past {int(STALE_AFTER)} s)",
            detail=f"{reading.deployments} deployment(s) measured, {newest}",
            hint=_STALE_HINT,
            metric_value=str(int(age)),
        )
    return check_result(
        "perf_board_stale",
        CheckStatus.PASS,
        f"the perf board builds from the database ({reading.deployments} "
        f"deployment(s) measured, {newest}) and no process recorded a failed "
        "refresh",
        detail=newest + scraped,
        metric_value=str(reading.deployments),
    )


def evaluate_excluding(orgs: list[int], checked: int) -> CheckResult:
    """Organizations whose own policy leaves nothing on sale."""
    if orgs:
        return check_result(
            "routing_policy_excludes_all",
            CheckStatus.WARN,
            f"{len(orgs)} organization(s) hold a routing policy that no offer on "
            "sale meets",
            detail="orgs " + ", ".join(str(o) for o in orgs[:SHOWN]),
            hint="Every accept of theirs is refused (409 no_offer_matches_policy "
            "or policy_unsatisfiable); POST /api/v1/route/explain names the "
            "fields responsible.",
            metric_value=str(len(orgs)),
        )
    return check_result(
        "routing_policy_excludes_all",
        CheckStatus.PASS,
        f"every organization policy of the {checked} checked leaves an offer on sale",
        metric_value="0",
    )


@dataclass(frozen=True, slots=True)
class OrgRefusals:
    """One organization's route decisions in the window and how many its
    policy refused."""

    org_id: int
    decisions: int
    refused: int


def evaluate_refusals(rows: list[OrgRefusals]) -> CheckResult:
    """The organizations whose policy refused more than
    :data:`REFUSAL_SHARE` of their accepts."""
    named = sorted(
        (
            r
            for r in rows
            if r.decisions >= REFUSAL_MIN_DECISIONS
            and Fraction(r.refused, r.decisions) > REFUSAL_SHARE
        ),
        key=lambda r: (-Fraction(r.refused, r.decisions), r.org_id),
    )
    if not named:
        return check_result(
            "route_refusal_ratio",
            CheckStatus.PASS,
            "no organization's policy refused more than "
            f"{int(REFUSAL_SHARE * 100)} % of its accepts in the last hour",
            metric_value="0",
        )
    return check_result(
        "route_refusal_ratio",
        CheckStatus.PASS,
        f"{len(named)} organization(s) had more than {int(REFUSAL_SHARE * 100)} % "
        "of their accepts refused by their own routing policy in the last hour",
        detail="; ".join(
            f"org {r.org_id}: {r.refused} of {r.decisions}" for r in named[:SHOWN]
        ),
        hint="Informational: their policy may be narrower than the market "
        "they buy from — /api/v1/route/explain shows why.",
        metric_value=str(len(named)),
    )


def evaluate_decision_drops(drops: list[WriterDrop]) -> CheckResult:
    """The route decision writer's drops recorded in the window."""
    count = sum(drop.rows for drop in drops)
    window = naturaldelta(delta_seconds(DROPS_WINDOW), style=DeltaStyle.EXACT)
    if count > 0:
        processes = sorted({f"{drop.host}:{drop.pid}" for drop in drops})
        return check_result(
            "route_decision_drops",
            CheckStatus.WARN,
            f"{len(processes)} serving process(es) dropped {count} route "
            f"decision(s) in the last {window}",
            detail=", ".join(processes[:SHOWN]),
            hint="The database refused the writer's flush for longer than its "
            f"buffer holds ({DECISION_MAX_PENDING} decisions), or refused "
            "decision rows themselves (logged by uid): explain has nothing for "
            "those requests. Telemetry only — every request's snapshot, and "
            "the route its fallback reads from it, is intact.",
            metric_value=str(count),
        )
    return check_result(
        "route_decision_drops",
        CheckStatus.PASS,
        f"no serving process recorded a dropped route decision in the last {window}",
        metric_value="0",
    )


# ── Database reads ───────────────────────────────────────────────────────────


async def _live_rows(db: Database, at: datetime) -> list[OfferIndex]:
    return (
        await OfferIndex.objects.using(db)
        .filter(OFFER_SPAN.contains(at))
        .order_by("offer_id")
        .all()
    )


async def _missing(db: Database) -> CheckResult:
    rows = await _live_rows(db, utc_now())
    missing = sorted(
        {
            row.deployment_id
            for row in rows
            if row.deployment_id is not None and row.deployment_policy_id is None
        }
    )
    return evaluate_missing_policies(missing)


async def _attestations(db: Database) -> CheckResult:
    now = utc_now()
    policies = (
        await DeploymentPolicy.objects.using(db)
        .filter(
            valid_until__isnull=True,
            attested_until__isnull=False,
            attested_until__lte=now + ATTESTATION_NOTICE,
        )
        .order_by("attested_until", "id")
        .all()
    )
    attested = [
        Attested(p.id, p.deployment_id, p.attested_until)
        for p in policies
        if p.attested_until is not None and p.attestation
    ]
    return evaluate_attestations(attested, now)


async def _excluding(db: Database) -> CheckResult:
    now = utc_now()
    policies = (
        await RoutingPolicy.objects.using(db)
        .filter(scope=PolicyScope.ORG)
        .current(now)
        .order_by("org_id")
        .limit(POLICY_ORGS_CHECKED)
        .all()
    )
    rows = await _live_rows(db, now)
    masks = {row.offer_id: row_mask(row, now) for row in rows}
    excluding: list[int] = []
    # The organization's own policy, in the currency its max_price names (a
    # request in another is not bounded by it): no principal, so no spend
    # ceiling binds.
    currencies: dict[int, str] = {}
    for policy in policies:
        price = stored(policy).body.max_price
        currencies[policy.org_id] = (
            DEFAULT_CURRENCY
            if price is None or price.currency is None
            else price.currency
        )
    for org_id in sorted(currencies):
        try:
            resolved = await routing_policy_for(
                org_id,
                None,
                None,
                None,
                (),
                db,
                currency=currencies[org_id],
                covering=union_mask(masks.values()),
            )
        except RoutingPolicyRefused:
            excluding.append(org_id)
            continue
        kept, _excluded = screen(rows, masks, resolved.compiled, 0)
        if not kept:
            excluding.append(org_id)
    return evaluate_excluding(excluding, len({p.org_id for p in policies}))


async def _refusals(db: Database) -> CheckResult:
    since = utc_now() - REFUSAL_WINDOW
    counts = (
        await RouteDecision.objects.using(db)
        .filter(decided_at__gte=since)
        .values("org_id", "outcome")
        .annotate(n=Count("id"))
        .all()
    )
    totals: dict[int, list[int]] = {}
    for row in counts:
        tally = totals.setdefault(int(row["org_id"]), [0, 0])
        n = int(row["n"])
        tally[0] += n
        if RouteOutcome(row["outcome"]) in REFUSED:
            tally[1] += n
    return evaluate_refusals(
        [OrgRefusals(org, total, refused) for org, (total, refused) in totals.items()]
    )


async def read_board_health(db: Database, scraped_age: float | None) -> BoardReading:
    """The perf board as the doctor reads it: built from the database as a
    serving process builds it, and the refresh failures every process
    recorded in :data:`BOARD_FAILURES_WINDOW`."""
    now = utc_now()
    read_error = ""
    deployments = 0
    newest_age: float | None = None
    try:
        board = await read_board(db, now)
    except DatabaseError as exc:
        read_error = type(exc).__name__
    else:
        deployments = len(board.entries)
        if board.newest_cell_end is not None:
            newest_age = max(0.0, (now - board.newest_cell_end).total_seconds())
    failures = (
        await WriterDrop.objects.using(db)
        .filter(
            ledger=PERF_BOARD_LEDGER,
            last_dropped_at__gte=now - BOARD_FAILURES_WINDOW,
        )
        .order_by("id")
        .all()
    )
    return BoardReading(
        read_error, deployments, newest_age, tuple(failures), scraped_age
    )


async def _drops(db: Database) -> CheckResult:
    since = utc_now() - DROPS_WINDOW
    drops = (
        await WriterDrop.objects.using(db)
        .filter(ledger=DECISIONS_LEDGER, last_dropped_at__gte=since)
        .all()
    )
    return evaluate_decision_drops(drops)


# ── The checks ───────────────────────────────────────────────────────────────


def deployment_policy_missing(ctx: DoctorContext) -> list[CheckResult]:
    """Every deployment serving an offer on sale declares a policy."""
    return on_database(ctx, "deployment_policy_missing", _missing)


def attestation_expiring(ctx: DoctorContext) -> list[CheckResult]:
    """No policy claims verified attributes past their lapse."""
    return on_database(ctx, "attestation_expiring", _attestations)


def perf_board_stale(ctx: DoctorContext) -> list[CheckResult]:
    """The perf board can be kept fresh: it builds from the database, no
    process recorded a failed refresh lately, and a scraped board (when
    there is a scrape) is within its stale bound."""
    ensure_scrape(ctx)
    scraped = (
        series_value(ctx.metrics_text, PERF_BOARD_AGE_SERIES)
        if ctx.metrics_text
        else None
    )

    async def read(db: Database) -> CheckResult:
        return evaluate_board(await read_board_health(db, scraped))

    return on_database(ctx, "perf_board_stale", read)


def routing_policy_excludes_all(ctx: DoctorContext) -> list[CheckResult]:
    """No organization's own policy leaves nothing on sale."""
    return on_database(ctx, "routing_policy_excludes_all", _excluding)


def route_refusal_ratio(ctx: DoctorContext) -> list[CheckResult]:
    """Which organizations' policies refuse most of their accepts."""
    return on_database(ctx, "route_refusal_ratio", _refusals)


def route_decision_drops(ctx: DoctorContext) -> list[CheckResult]:
    """No serving process's route decision writer dropped a decision."""
    return on_database(ctx, "route_decision_drops", _drops)


def evaluate_spot_signals(signals: Signals) -> CheckResult:
    """The spot market's manipulation signals as the operator's finding: a
    PASS when nothing passed a threshold, else a WARN naming the offers
    whose bait score or withdrawn asks passed theirs and the providers whose
    asks moved together — for the operator to look at; nothing is done
    automatically (:func:`~services.marketplace.spot.suspend_spot` is the
    operator's)."""
    flagged = signals.flagged
    if not flagged and not signals.collusion:
        return check_result(
            "spot_signals",
            CheckStatus.PASS,
            f"no spot manipulation signal over the last hour "
            f"({len(signals.bait)} spot offer(s) read)",
            metric_value="0",
        )
    named = [
        f"offer {b.offer_id} bait {b.score_bps} bps over {b.sales} sale(s), "
        f"{b.withdrawn} ask(s) withdrawn before a fill"
        for b in flagged[:SHOWN]
    ] + [
        f"model {p.model_id}: providers {p.provider_a} and {p.provider_b} moved "
        f"together in {p.co_moves} minute(s)"
        for p in signals.collusion[:SHOWN]
    ]
    return check_result(
        "spot_signals",
        CheckStatus.WARN,
        f"{len(flagged)} spot offer(s) and {len(signals.collusion)} provider "
        "pair(s) show manipulation signals over the last hour",
        detail="; ".join(named),
        hint="Read GET /api/internal/spot; an operator may "
        "suspend an offer's spot price (POST /api/operator/offers/{id}/spot/"
        "suspend) — nothing is done automatically.",
        metric_value=str(len(flagged) + len(signals.collusion)),
    )


async def read_spot_signals(
    db: Database, now: datetime | None = None, limit: int = SIGNAL_MAX_TICKS
) -> CheckResult:
    """The ``spot_signals`` finding over the last hour: what
    :func:`evaluate_spot_signals` makes of the signals, or a WARN naming why
    they were not read (past ``limit`` ticks — withheld, never cut); ``now``
    states the instant (a test's), else the database's clock."""
    try:
        signals = await read_signals(db, now=now, limit=limit)
    except SignalsTooLarge as exc:
        return check_result(
            "spot_signals",
            CheckStatus.WARN,
            f"the spot manipulation signals were not read: {exc}",
            hint="The signals read is bounded (SIGNAL_MAX_TICKS ticks taking "
            "effect in the last hour); past it they are withheld, never cut.",
        )
    return evaluate_spot_signals(signals)


async def read_index_masks(db: Database) -> CheckResult:
    """Every offer index mask within the committed attribute registry."""
    registry = await committed_registry(db)
    beyond = [
        row.offer_id
        for row in await OfferIndex.objects.using(db).order_by("offer_id").all()
        if not registry.covers(
            decode_mask(row.attr_mask) | decode_mask(row.attr_mask_lapsed)
        )
    ]
    if beyond:
        return check_result(
            "index_mask_beyond_registry",
            CheckStatus.FAIL,
            f"{len(beyond)} offer index row(s) carry a bit past the committed "
            f"attribute registry's {registry.width}",
            detail="offers " + ", ".join(str(o) for o in beyond[:SHOWN]),
            hint="The index and the registry disagree: routing answers 500 for "
            "these and the book skips its market watches "
            "(hyperdjango_marketplace_watch_judging_skipped_total). Rebuild "
            "the listings' index rows.",
            metric_value=str(len(beyond)),
        )
    return check_result(
        "index_mask_beyond_registry",
        CheckStatus.PASS,
        f"every offer index mask is within the committed registry's "
        f"{registry.width} bits",
        metric_value="0",
    )


def index_mask_beyond_registry(ctx: DoctorContext) -> list[CheckResult]:
    """The offer index and the attribute registry agree."""
    return on_database(ctx, "index_mask_beyond_registry", read_index_masks)


def spot_signals(ctx: DoctorContext) -> list[CheckResult]:
    """The spot market's bait and collusion signals, named to the operator."""
    return on_database(ctx, "spot_signals", read_spot_signals)


ROUTING_CHECKS = (
    ("deployment_policy_missing", deployment_policy_missing),
    ("attestation_expiring", attestation_expiring),
    ("perf_board_stale", perf_board_stale),
    ("routing_policy_excludes_all", routing_policy_excludes_all),
    ("route_refusal_ratio", route_refusal_ratio),
    ("route_decision_drops", route_decision_drops),
    ("spot_signals", spot_signals),
    ("index_mask_beyond_registry", index_mask_beyond_registry),
)
"""Every routing check, by name — what the application registers."""


def install_routing_checks(app) -> None:
    """Register every routing check on ``app`` (category ``marketplace``)."""
    for name, check in ROUTING_CHECKS:
        app.doctor_check(DOCTOR_CATEGORY, name)(check)
