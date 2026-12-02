"""The analytics' ``hyper doctor`` checks (category ``marketplace``).

Registered on the service's application beside the service's other checks
(:mod:`services.marketplace.checks`, whose helpers run each on a connection of
its own and SKIP when the run has no database):

``marketplace.analytics_lag``     WARN when the oldest attempt fact or ledger
                                  line the rollup job has not folded was
                                  written more than :data:`LAG_WARN` ago, FAIL
                                  past :data:`LAG_FAIL` — every analytics
                                  surface is that far behind.
``marketplace.analytics_gaps``    WARN when, in the last :data:`GAPS_WINDOW`,
                                  the job gave up on ids of a source after the
                                  grace (a row committed there later is never
                                  folded) or passed rows it could not fold (a
                                  ledger line with no snapshot). Ids proven
                                  empty (burned: a rolled-back write, an id an
                                  ``ON CONFLICT DO NOTHING`` spent) are routine
                                  and never warn.
``marketplace.timing_writer_drops`` WARN when any serving process dropped
                                  attempt rows from its buffered writer in
                                  the last :data:`DROPS_WINDOW` — read from
                                  the drop records each process writes after
                                  its next flush that succeeds
                                  (:class:`~services.marketplace.models.WriterDrop`),
                                  so every process and processes since gone
                                  are counted, not one live counter.
``marketplace.attribution_quality`` PASS, naming the organizations that sent
                                  more than half their requests over the last
                                  week with no application attributed — the
                                  doctor has no informational status, so the
                                  finding is the detail of a pass.
``marketplace.public_k_config``   FAIL when the public leaderboard's k is
                                  under :data:`PUBLIC_K_FLOOR` — a cell of so
                                  few customers describes them.
``marketplace.rollup_cardinality`` WARN when one hour of the last day wrote
                                  more rollup rows than
                                  ``MARKETPLACE_ANALYTICS_MAX_CELLS_PER_HOUR``
                                  (the per-organization cap —
                                  ``MARKETPLACE_ANALYTICS_MAX_CELLS`` — is
                                  what bounds a customer's cells; this
                                  watches the total).
"""

from datetime import datetime, timedelta
from fractions import Fraction

from hyperdjango.clock import utc_now
from hyperdjango.conf import SettingDefinition, get_setting, register_setting
from hyperdjango.database import Database
from hyperdjango.doctor import CheckResult, CheckStatus, DoctorContext
from hyperdjango.expressions import Count
from hyperdjango.timedeltas import DeltaStyle, delta_seconds, naturaldelta
from services.marketplace.analytics import TIMING_MAX_PENDING, TIMINGS_LEDGER
from services.marketplace.analytics_disclosure import PUBLIC_K
from services.marketplace.analytics_internal import org_attribution
from services.marketplace.analytics_read import trailing_span
from services.marketplace.checks import DOCTOR_CATEGORY, check_result, on_database
from services.marketplace.models import (
    PerfRollup,
    ProbePlan,
    ProbeState,
    RollupBucket,
    WriterDrop,
)
from services.marketplace.probe_identity import PROBE_ORG, probe_org
from services.marketplace.rollups import SourceLag, source_lags

LAG_WARN = timedelta(minutes=5)
LAG_FAIL = timedelta(minutes=30)

PUBLIC_K_FLOOR = 3
"""The smallest k the public leaderboard may run with."""

ATTRIBUTION_SHARE = Fraction(1, 2)
"""The unattributed share past which an organization is named."""

ATTRIBUTION_WINDOW = timedelta(days=7)

CARDINALITY_WINDOW = timedelta(hours=24)

SHOWN = 10
"""How many organizations or hours a finding names."""

GAPS_WINDOW = timedelta(hours=24)
"""How far back an id given up on, or an unfoldable row, is a finding."""

DROPS_WINDOW = timedelta(hours=24)
"""How far back a recorded drop is a finding."""

MAX_CELLS_PER_HOUR = "MARKETPLACE_ANALYTICS_MAX_CELLS_PER_HOUR"
"""The setting: rollup rows one hour may write before the doctor warns."""

register_setting(
    SettingDefinition(
        name=MAX_CELLS_PER_HOUR,
        type=int,
        default=100_000,
        min_value=1,
        max_value=100_000_000,
        description="rollup rows one hour of analytics may write before "
        "`hyper doctor` warns (marketplace.rollup_cardinality)",
    )
)


# ── Pure verdicts ────────────────────────────────────────────────────────────


def evaluate_lag(lags: list[SourceLag], now: datetime) -> CheckResult:
    """The lag verdict over each source's oldest unfolded row."""
    behind = [
        (lag, now - lag.oldest_unfolded)
        for lag in lags
        if lag.oldest_unfolded is not None
    ]
    worst = max((age for _, age in behind), default=timedelta(0))
    detail = "; ".join(
        f"{lag.source.value}: {int(age.total_seconds())} s" for lag, age in behind
    )
    seconds = str(int(worst.total_seconds()))
    if worst > LAG_FAIL:
        return check_result(
            "analytics_lag",
            CheckStatus.FAIL,
            f"the analytics rollup is {seconds} s behind",
            detail=detail,
            hint="The rollup job (marketplace.analytics_rollup, every minute on "
            "the settlement scheduler) is stopped or cannot keep up: check the "
            "task scheduler and hyperdjango_marketplace_analytics_lag_seconds.",
            metric_value=seconds,
        )
    if worst > LAG_WARN:
        return check_result(
            "analytics_lag",
            CheckStatus.WARN,
            f"the analytics rollup is {seconds} s behind",
            detail=detail,
            hint="Every analytics surface is that far behind; the job folds "
            "5 000 rows per transaction for 45 s a tick.",
            metric_value=seconds,
        )
    return check_result(
        "analytics_lag",
        CheckStatus.PASS,
        f"the analytics rollup is within {int(LAG_WARN.total_seconds())} s of "
        "its sources",
        detail=detail,
        metric_value=seconds,
    )


def _recent(at: datetime | None, since: datetime) -> bool:
    return at is not None and at >= since


def evaluate_gaps(lags: list[SourceLag], now: datetime) -> CheckResult:
    """The holes verdict over the last :data:`GAPS_WINDOW`: an id GIVEN UP
    after the grace (a row committed there later is never folded) or a row
    read and not foldable is a finding; an id proven empty (burned — a
    rolled-back write, an id an ``ON CONFLICT DO NOTHING`` spent) is routine
    and never one. A finding older than the window no longer warns."""
    since = now - GAPS_WINDOW
    window = naturaldelta(delta_seconds(GAPS_WINDOW), style=DeltaStyle.EXACT)
    gave_up = [lag for lag in lags if _recent(lag.skipped_at, since)]
    unfoldable = [lag for lag in lags if _recent(lag.unfoldable_at, since)]
    waiting = [lag.source.value for lag in lags if lag.waiting_on_gap]
    life = "; ".join(
        f"{lag.source.value}: burned {lag.burned}, given up {lag.skipped}, "
        f"unfoldable {lag.unfoldable}"
        for lag in lags
    )
    if gave_up or unfoldable:
        parts = [
            f"{lag.source.value} gave up on ids, last {lag.skipped_at.isoformat()}"
            for lag in gave_up
            if lag.skipped_at is not None
        ] + [
            f"{lag.source.value} passed unfoldable rows, last "
            f"{lag.unfoldable_at.isoformat()}"
            for lag in unfoldable
            if lag.unfoldable_at is not None
        ]
        return check_result(
            "analytics_gaps",
            CheckStatus.WARN,
            f"in the last {window} the rollup passed facts it never folds: "
            + "; ".join(parts),
            detail=f"over the cursors' life: {life}",
            hint="Given up: a transaction held an id past "
            "MARKETPLACE_ANALYTICS_GAP_GRACE and its row, if it committed, is "
            "never folded (hyperdjango_watermark_ids_skipped_total) — raise the "
            "grace if writers hold long transactions. Unfoldable: a ledger line "
            "named a request with no snapshot (the job logs its id at ERROR; "
            "hyperdjango_watermark_rows_unfoldable_total).",
            metric_value=str(
                sum(lag.skipped for lag in gave_up)
                + sum(lag.unfoldable for lag in unfoldable)
            ),
        )
    return check_result(
        "analytics_gaps",
        CheckStatus.PASS,
        f"in the last {window} the rollup gave up on no id and passed no "
        "unfoldable row"
        + (f" (waiting on a hole now: {', '.join(waiting)})" if waiting else ""),
        detail=life,
        metric_value="0",
    )


def evaluate_drops(drops: list[WriterDrop]) -> CheckResult:
    """The attempt writer's drops recorded in the window, by every serving
    process (:class:`~services.marketplace.models.WriterDrop`)."""
    count = sum(drop.rows for drop in drops)
    window = naturaldelta(delta_seconds(DROPS_WINDOW), style=DeltaStyle.EXACT)
    if count > 0:
        processes = sorted({f"{drop.host}:{drop.pid}" for drop in drops})
        last = max(drop.last_dropped_at for drop in drops)
        return check_result(
            "timing_writer_drops",
            CheckStatus.WARN,
            f"{len(processes)} serving process(es) dropped {count} attempt "
            f"row(s) from their buffers in the last {window}",
            detail=f"last drop {last.isoformat()}; " + ", ".join(processes[:SHOWN]),
            hint="The database refused the writer's flush for longer than its "
            f"buffer holds ({TIMING_MAX_PENDING} rows): those attempts are "
            "missing from the analytics. Telemetry only — no money is lost.",
            metric_value=str(count),
        )
    return check_result(
        "timing_writer_drops",
        CheckStatus.PASS,
        f"no serving process recorded a dropped attempt row in the last {window}",
        metric_value="0",
    )


def evaluate_k(k: int) -> CheckResult:
    """The public leaderboard's k-anonymity setting."""
    if k < PUBLIC_K_FLOOR:
        return check_result(
            "public_k_config",
            CheckStatus.FAIL,
            f"{PUBLIC_K} is {k}: a published cell may describe fewer than "
            f"{PUBLIC_K_FLOOR} customers",
            hint=f"Set {PUBLIC_K} to {PUBLIC_K_FLOOR} or more (5 by default).",
            metric_value=str(k),
        )
    return check_result(
        "public_k_config",
        CheckStatus.PASS,
        f"the public leaderboard publishes cells of {k} customers or more",
        metric_value=str(k),
    )


def evaluate_cardinality(per_hour: dict[datetime, int], cap: int) -> CheckResult:
    """The rollup rows written per hour against the cap."""
    over = sorted(
        ((start, n) for start, n in per_hour.items() if n > cap),
        key=lambda item: -item[1],
    )
    peak = max(per_hour.values(), default=0)
    if over:
        return check_result(
            "rollup_cardinality",
            CheckStatus.WARN,
            f"{len(over)} hour(s) wrote more than {cap} rollup rows (peak {peak})",
            detail="; ".join(f"{start.isoformat()}: {n}" for start, n in over[:SHOWN]),
            hint="Cells multiply by customer apps and keys: lower "
            "MARKETPLACE_ANALYTICS_MAX_CELLS (per organization and bucket) or "
            f"raise {MAX_CELLS_PER_HOUR} if this is the market's true size.",
            metric_value=str(peak),
        )
    return check_result(
        "rollup_cardinality",
        CheckStatus.PASS,
        f"no hour of the last day wrote more than {cap} rollup rows (peak {peak})",
        metric_value=str(peak),
    )


# ── Database reads ───────────────────────────────────────────────────────────


async def _lag(db: Database) -> CheckResult:
    return evaluate_lag(await source_lags(db), utc_now())


async def _gaps(db: Database) -> CheckResult:
    return evaluate_gaps(await source_lags(db), utc_now())


async def _attribution(db: Database) -> CheckResult:
    window = trailing_span(ATTRIBUTION_WINDOW, utc_now())
    named = [
        a
        for a in await org_attribution(window, db)
        if a.share is not None and a.share > ATTRIBUTION_SHARE
    ]
    if not named:
        return check_result(
            "attribution_quality",
            CheckStatus.PASS,
            "no organization sent more than half its requests unattributed",
            metric_value="0",
        )
    return check_result(
        "attribution_quality",
        CheckStatus.PASS,
        f"{len(named)} organization(s) sent more than half their requests over "
        "the last week unattributed",
        detail="; ".join(
            f"org {a.org_id}: {a.unattributed} of {a.requests}" for a in named[:SHOWN]
        ),
        hint="Informational: their analytics by application are thin. They "
        "can register apps and bind keys (/portal/apps).",
        metric_value=str(len(named)),
    )


async def _drops(db: Database) -> CheckResult:
    since = utc_now() - DROPS_WINDOW
    drops = (
        await WriterDrop.objects.using(db)
        .filter(ledger=TIMINGS_LEDGER, last_dropped_at__gte=since)
        .all()
    )
    return evaluate_drops(drops)


async def _cardinality(db: Database) -> CheckResult:
    since = utc_now() - CARDINALITY_WINDOW
    counts = (
        await PerfRollup.objects.using(db)
        .filter(bucket=RollupBucket.HOUR, bucket_start__gte=since)
        .values("bucket_start")
        .annotate(n=Count("id"))
        .all()
    )
    per_hour = {row["bucket_start"]: int(row["n"]) for row in counts}
    return evaluate_cardinality(per_hour, int(get_setting(MAX_CELLS_PER_HOUR)))


PROBE_FAILURES_WARN = 3
"""Probes of one deployment failing this many times in a row is a WARN."""


async def read_probes(db: Database) -> CheckResult:
    """The synthetic probes run: a probe organization exists when plans are
    in force, and no deployment's probes keep failing."""
    now = await db.query_val("SELECT clock_timestamp()")
    plans = await ProbePlan.objects.using(db).current(now).count()
    if not plans:
        return check_result(
            "synthetic_probes", CheckStatus.PASS, "no probe plan in force"
        )
    if await probe_org(db) is None:
        return check_result(
            "synthetic_probes",
            CheckStatus.WARN,
            f"{plans} probe plan(s) in force and no probe organization: nothing "
            "is probed",
            hint=f"create the organization {PROBE_ORG} names (the operator's own)",
        )
    failing = (
        await ProbeState.objects.using(db)
        .filter(failures__gte=PROBE_FAILURES_WARN)
        .order_by("deployment_id")
        .all()
    )
    if failing:
        return check_result(
            "synthetic_probes",
            CheckStatus.WARN,
            f"{len(failing)} deployment(s) whose probes failed "
            f"{PROBE_FAILURES_WARN}+ times in a row",
            detail="; ".join(
                f"deployment {f.deployment_id}: {f.status} {f.detail[:80]}"
                for f in failing[:10]
            ),
            metric_value=str(len(failing)),
        )
    return check_result(
        "synthetic_probes",
        CheckStatus.PASS,
        f"{plans} probe plan(s) in force, none failing",
        metric_value="0",
    )


# ── The checks ───────────────────────────────────────────────────────────────


def analytics_lag(ctx: DoctorContext) -> list[CheckResult]:
    """The rollup job keeps up with its sources."""
    return on_database(ctx, "analytics_lag", _lag)


def analytics_gaps(ctx: DoctorContext) -> list[CheckResult]:
    """The rollup job has passed no fact as a permanent hole."""
    return on_database(ctx, "analytics_gaps", _gaps)


def attribution_quality(ctx: DoctorContext) -> list[CheckResult]:
    """Which organizations send mostly unattributed traffic."""
    return on_database(ctx, "attribution_quality", _attribution)


def rollup_cardinality(ctx: DoctorContext) -> list[CheckResult]:
    """No hour of the last day wrote more rollup rows than the cap."""
    return on_database(ctx, "rollup_cardinality", _cardinality)


def timing_writer_drops(ctx: DoctorContext) -> list[CheckResult]:
    """No serving process's attempt writer dropped a row in the window."""
    return on_database(ctx, "timing_writer_drops", _drops)


def synthetic_probes(ctx: DoctorContext) -> list[CheckResult]:
    """Probe plans are probed, and keep answering."""
    return on_database(ctx, "synthetic_probes", read_probes)


def public_k_config(ctx: DoctorContext) -> list[CheckResult]:
    """The public leaderboard's k-anonymity is at least the floor."""
    return [evaluate_k(int(get_setting(PUBLIC_K)))]


ANALYTICS_CHECKS = (
    ("analytics_lag", analytics_lag),
    ("analytics_gaps", analytics_gaps),
    ("timing_writer_drops", timing_writer_drops),
    ("attribution_quality", attribution_quality),
    ("public_k_config", public_k_config),
    ("rollup_cardinality", rollup_cardinality),
    ("synthetic_probes", synthetic_probes),
)
"""Every analytics check, by name — what the application registers."""


def install_analytics_checks(app) -> None:
    """Register every analytics check on ``app`` (category ``marketplace``)."""
    for name, check in ANALYTICS_CHECKS:
        app.doctor_check(DOCTOR_CATEGORY, name)(check)
