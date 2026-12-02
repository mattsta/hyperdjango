"""HyperPager's doctor checks (``hyper doctor --app services.hyperpager.app:app``).

``pager/stuck_escalations`` — claim I5 says no incident ends silently stuck.
Two states break it, and nothing else would show them:

* a pager deadline (an escalation step, a delayed message, an ack timeout,
  a snooze end, an auto-resolve) that spent its attempts and is DEAD_LETTERED —
  its handler raised every time, so what it should have done never happened;
* an escalation run still RUNNING with no step deadline queued — it will
  never page anyone again.

Either is a FAIL naming how many and the newest, so an operator looks at the
deadline's ``last_error`` (``hyper_deadlines``) and the run.

``pager/ingest_to_page_slo`` — I10's burn over the last hour, read from the
database (row C15): for every event intake in the hour that paged, the
time from its start to its first page as the intake itself measured it
(``Page.intake_us``, row C38); the share over ``i10_budget_ms`` against the
1 − objective the SLO allows is the burn rate — WARN at 1 (the error budget
spent as fast as it accrues), FAIL at :data:`FAST_BURN` (the fast-burn rate
of the SRE workbook's one-hour window: 2 % of a 30-day budget in an hour).
With fewer than ``i10_min_sample`` intakes in the hour it reports them and
passes no verdict.

``pager/undelivered_pages`` — page messages that will never be delivered
(dead: refused for good or attempts spent; failed: the provider's receipt
said it never arrived) in the last day: a FAIL naming
how many, to how many people, and the newest reason.

``pager/stuck_pages`` — page messages still queued or sending with no change
for longer than ``MESSAGE_STUCK_SECONDS`` (row C40): no worker is sending
them, and nothing has failed yet to say so — a FAIL naming the oldest.

``pager/alert_history`` — the bound on an open alert's stored history
(``alert_history_max``, compaction): a WARN when it cannot hold — it does not
exceed what one key can hold unsettled at the ingest ceiling — or when an
open alert stores past it now.

``pager/ingest_rejections`` — ingest requests refused in the last hour:
a key or signature that did not verify (guard denials, SNS signature
failures) or a plan tier's rate limit, on the ingest paths, from the
security trail: a WARN naming how many and where — a monitor misconfigured,
a source past its plan, or someone probing.
"""

from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from fractions import Fraction

from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.deadlines import Deadline, DeadlineState
from hyperdjango.doctor import CheckResult, CheckStatus, DoctorContext
from hyperdjango.doctor.database_read import read_database
from hyperdjango.expressions import Count, F
from hyperdjango.messaging import (
    ContactMethod,
    DeliveryState,
    MessageDelivery,
    channel_names,
    stuck_deliveries,
)
from hyperdjango.security import SecurityEvent, SecurityLogEntry
from hyperdjango.sketch import quantile_rank
from services.hyperpager.config import load_hyperpager_config
from services.hyperpager.escalation_runs import RUN_SUBJECT, STEP_KIND
from services.hyperpager.events import (
    ALERT_HISTORY_MAX,
    COMPACTION_KEPT_MAX,
    UNSETTLED_AT_CEILING,
)
from services.hyperpager.models.escalation_runs import EscalationRun, Page, RunState
from services.hyperpager.models.events import Alert, AlertState, IntegrationKey
from services.hyperpager.models.paging import PageRule
from services.hyperpager.observability import I10Budget, budget

DOCTOR_CATEGORY = "pager"
INGEST_CEILING = load_hyperpager_config().ingest_ceiling_per_minute
SHOWN = 10
FAST_BURN = 14.4
"""The burn rate that FAILs ``ingest_to_page_slo``."""
SLO_WINDOW = timedelta(hours=1)
SLO_SAMPLE_MAX = 5000
"""The newest incidents of the window the SLO reading measures."""
UNDELIVERED_WINDOW = timedelta(days=1)
REJECTION_WINDOW = timedelta(hours=1)
INGEST_PREFIX = "/v2/"
PAGE_PURPOSE = "pager.page"
_REJECTIONS = (
    SecurityEvent.AUTH_REQUIRED.value,
    SecurityEvent.PERMISSION_DENIED.value,
    SecurityEvent.INVALID_TOKEN.value,
    # A plan tier's 429: the source's events are refused (row C32).
    SecurityEvent.RATE_LIMIT_HIT.value,
)


def check_result(
    name: str,
    status: CheckStatus,
    message: str,
    *,
    detail: str = "",
    hint: str = "",
    metric_value: str = "",
) -> CheckResult:
    return CheckResult(
        name=name,
        category=DOCTOR_CATEGORY,
        status=status,
        message=message,
        detail=detail,
        hint=hint,
        metric_value=metric_value,
    )


def on_database(
    ctx: DoctorContext, name: str, read: Callable[[Database], Awaitable[CheckResult]]
) -> list[CheckResult]:
    return read_database(ctx, DOCTOR_CATEGORY, name, read)


async def stuck_escalations_reading(db: Database) -> CheckResult:
    """The finding: dead-lettered pager deadlines and RUNNING runs with nothing queued."""
    dead = Deadline.objects.using(db).filter(
        kind__startswith="pager.", state=DeadlineState.DEAD_LETTERED
    )
    dead_lettered = await dead.count()
    newest = await dead.order_by("-id").first() if dead_lettered else None
    running = (
        await EscalationRun.objects.using(db)
        .unscoped()
        .filter(state=RunState.RUNNING)
        .values_list("id", flat=True)
        .all()
    )
    queued = (
        set(
            await Deadline.objects.using(db)
            .filter(
                kind=STEP_KIND,
                subject_type=RUN_SUBJECT,
                state=DeadlineState.QUEUED,
                subject_id__in=list(running),
            )
            .values_list("subject_id", flat=True)
            .all()
        )
        if running
        else set()
    )
    stalled = sorted(r for r in running if r not in queued)
    if not dead_lettered and not stalled:
        return check_result(
            "stuck_escalations",
            CheckStatus.PASS,
            "no pager deadline is dead-lettered and every running escalation has its next step queued",
            metric_value="0",
        )
    parts = []
    if newest is not None:
        parts.append(
            f"{dead_lettered} pager deadline(s) dead-lettered (newest: {newest.kind} for "
            f"{newest.subject_type} {newest.subject_id}: {newest.last_error[:120]})"
        )
    if stalled:
        parts.append(
            f"{len(stalled)} escalation run(s) RUNNING with no step queued "
            f"(e.g. runs {stalled[:SHOWN]})"
        )
    return check_result(
        "stuck_escalations",
        CheckStatus.FAIL,
        "; ".join(parts),
        hint="An incident here will not page again on its own. Read the dead-lettered "
        "deadline's last_error in hyper_deadlines; a person can acknowledge, "
        "reassign or resolve the incident, which restarts or ends its run.",
        metric_value=str(dead_lettered + len(stalled)),
    )


def stuck_escalations(ctx: DoctorContext) -> list[CheckResult]:
    """No incident is silently stuck (claim I5)."""
    return on_database(ctx, "stuck_escalations", stuck_escalations_reading)


async def ingest_to_page_seconds(
    db: Database, *, at: datetime | None = None
) -> list[float]:
    """For every event intake in the hour before ``at`` that paged: the
    seconds from its start to its first page, as the intake measured it on
    its own clock (``Page.intake_us``, row C38) — the same number
    ``hyperdjango_pager_ingest_to_page_seconds`` observed, never a difference of two
    rows' timestamps."""
    now = at if at is not None else utc_now()
    first: dict[int, int] = {}
    for page in (
        await Page.objects.using(db)
        .unscoped()
        .filter(at__gte=now - SLO_WINDOW, at__lte=now, intake_us__isnull=False)
        .order_by("-id")
        .limit(SLO_SAMPLE_MAX)
        .only("incident_id", "intake_us")
        .all()
    ):
        assert page.intake_us is not None  # filtered
        first[page.incident_id] = page.intake_us
    return [us / 1e6 for us in first.values()]


def slo_finding(seconds: list[float], slo: I10Budget) -> CheckResult:
    """The I10 burn of ``seconds`` (one per paging incident)."""
    name = "ingest_to_page_slo"
    if not seconds:
        return check_result(
            name,
            CheckStatus.PASS,
            "no incident paged in the last hour",
            metric_value="0",
        )
    ordered = sorted(seconds)
    over = sum(1 for s in ordered if s * 1000 > slo.budget_ms)
    # Nearest rank, the platform's one quantile (hyperdjango.sketch).
    p50 = ordered[quantile_rank(Fraction(1, 2), len(ordered)) - 1]
    p99 = ordered[quantile_rank(Fraction(99, 100), len(ordered)) - 1]
    measured = (
        f"{len(ordered)} paging intake(s): p50 {p50 * 1000:.1f} ms, "
        f"p99 {p99 * 1000:.1f} ms, {over} over the {slo.budget_ms} ms budget"
    )
    if len(ordered) < slo.min_sample:
        # Too few to be a rate: one slow intake in a quiet hour is a 100 %
        # share over budget, which is not a burn.
        return check_result(
            name,
            CheckStatus.PASS,
            f"{measured} — fewer than the {slo.min_sample} a burn rate is judged from",
            metric_value=str(len(ordered)),
        )
    share = over / len(ordered)
    allowed = (1000 - slo.objective_per_mille) / 1000
    burn = share / allowed
    message = f"{measured} — burn rate {burn:.2f}"
    status = (
        CheckStatus.FAIL
        if burn >= FAST_BURN
        else CheckStatus.WARN
        if burn >= 1
        else CheckStatus.PASS
    )
    return check_result(
        name,
        status,
        message,
        hint=""
        if status is CheckStatus.PASS
        else "Pages are slower than I10 promises: hyperdjango_pager_ingest_to_page_seconds "
        "shows when it began; the database (pool waits, slow statements) and the "
        "host's load are where an intake's time goes.",
        metric_value=f"{burn:.3f}",
    )


async def ingest_to_page_slo_reading(db: Database) -> CheckResult:
    return slo_finding(await ingest_to_page_seconds(db), budget())


def ingest_to_page_slo(ctx: DoctorContext) -> list[CheckResult]:
    """I10's burn over the last hour."""
    return on_database(ctx, "ingest_to_page_slo", ingest_to_page_slo_reading)


async def undelivered_pages_reading(
    db: Database, *, at: datetime | None = None
) -> CheckResult:
    now = at if at is not None else utc_now()
    lost = MessageDelivery.objects.using(db).filter(
        purpose=PAGE_PURPOSE,
        # Dead (refused for good, attempts spent) or FAILED (the provider
        # later said it never arrived, row C45): nobody was reached.
        state__in=[DeliveryState.DEAD_LETTERED, DeliveryState.FAILED],
        settled_at__gte=now - UNDELIVERED_WINDOW,
    )
    per_person = (
        await lost.values("user_id").annotate(n=Count("id")).order_by("user_id").all()
    )
    dead = sum(int(row["n"]) for row in per_person)
    newest = (
        await lost.order_by("-settled_at", "-id").only("channel", "last_error").first()
    )
    if newest is None:
        return check_result(
            "undelivered_pages",
            CheckStatus.PASS,
            "every page message of the last day was delivered or is still on its way",
            metric_value="0",
        )
    return check_result(
        "undelivered_pages",
        CheckStatus.FAIL,
        f"{dead} page message(s) to {len(per_person)} person(s) will never be "
        f"delivered (newest, {newest.channel}: {newest.last_error[:120]})",
        hint="Those people were not reached on that channel: check the "
        "provider's configuration and the contact methods; the escalation went "
        "on to its next level as the policy says.",
        metric_value=str(dead),
    )


def undelivered_pages(ctx: DoctorContext) -> list[CheckResult]:
    """No page message silently undelivered."""
    return on_database(ctx, "undelivered_pages", undelivered_pages_reading)


async def stuck_pages_reading(
    db: Database, *, at: datetime | None = None
) -> CheckResult:
    """Page messages still queued or sending with no change for longer than
    ``MESSAGE_STUCK_SECONDS`` (row C40): no worker is sending them — the
    person is not being reached, and nothing has failed yet to say so."""
    found = await stuck_deliveries(purpose=PAGE_PURPOSE, at=at, db=db)
    after, stuck, oldest = found.after, found.count, found.oldest
    if oldest is None:
        return check_result(
            "stuck_pages",
            CheckStatus.PASS,
            "no page message has waited unsent for over "
            f"{int(after.total_seconds())} s",
            metric_value="0",
        )
    return check_result(
        "stuck_pages",
        CheckStatus.FAIL,
        f"{stuck} page message(s) queued or sending with no change for over "
        f"{int(after.total_seconds())} s (oldest: delivery {oldest.id} on "
        f"{oldest.channel}, {oldest.state.value} since "
        f"{oldest.updated_at.isoformat()})",
        hint="The messages queue's workers are not running or cannot reach "
        "the database (readiness: hyperpager.messages.workers); a delivery whose worker "
        "was lost is sent again once its lease lapses.",
        metric_value=str(stuck),
    )


def stuck_pages(ctx: DoctorContext) -> list[CheckResult]:
    """No page message silently waiting unsent."""
    return on_database(ctx, "stuck_pages", stuck_pages_reading)


async def ingest_rejections_reading(
    db: Database, *, at: datetime | None = None
) -> CheckResult:
    now = at if at is not None else utc_now()
    paths = {
        str(row["path"] or ""): int(row["n"])
        for row in await SecurityLogEntry.objects.using(db)
        .filter(
            event__in=list(_REJECTIONS),
            path__startswith=INGEST_PREFIX,
            timestamp__gte=now - REJECTION_WINDOW,
        )
        .values("path")
        .annotate(n=Count("id"))
        .order_by("path")
        .all()
    }
    refused = sum(paths.values())
    if not refused:
        return check_result(
            "ingest_rejections",
            CheckStatus.PASS,
            "no integration was refused in the last hour",
            metric_value="0",
        )
    worst = sorted(paths.items(), key=lambda kv: (-kv[1], kv[0]))[:3]
    return check_result(
        "ingest_rejections",
        CheckStatus.WARN,
        f"{refused} ingest request(s) refused in the last hour: "
        + ", ".join(f"{path} ×{n}" for path, n in worst),
        hint="A monitor whose integration key, Alertmanager bearer or SNS "
        "signature does not verify is losing its events: check its key (rotated "
        "or revoked?) and its URL; the same addresses again and again are a probe.",
        metric_value=str(refused),
    )


async def ingest_payload_refusals_reading(
    db: Database, *, at: datetime | None = None
) -> CheckResult:
    """Integration keys whose source sent something ingest refused (a body or
    a mapping that did not hold) in the last hour (row C33)."""
    now = at if at is not None else utc_now()
    keys = (
        IntegrationKey.objects.unscoped()
        .using(db)
        .filter(last_refused_at__gte=now - REJECTION_WINDOW)
    )
    # Every such key counted (not only the ones a page would show), the
    # newest read.
    refused = await keys.count()
    newest = (
        await keys.order_by("-last_refused_at")
        .only("key_prefix", "service_id", "last_refusal")
        .first()
        if refused
        else None
    )
    if newest is None:
        return check_result(
            "ingest_payload_refusals",
            CheckStatus.PASS,
            "no source's events were refused for what they said in the last hour",
            metric_value="0",
        )
    return check_result(
        "ingest_payload_refusals",
        CheckStatus.WARN,
        f"{refused} integration key(s) had events refused in the last hour "
        f"(newest: key {newest.key_prefix}, service {newest.service_id}: "
        f"{newest.last_refusal[:160]})",
        hint="That source pages nobody while it is refused: its payload shape "
        "changed or its mapping no longer holds. The key's answer "
        "(/api/services/{id}/keys) shows the last refusal; preview the mapping "
        "against a real body (/api/mappings/preview).",
        metric_value=str(refused),
    )


def ingest_payload_refusals(ctx: DoctorContext) -> list[CheckResult]:
    """Sources whose events ingest refused for what they said."""
    return on_database(ctx, "ingest_payload_refusals", ingest_payload_refusals_reading)


def ingest_rejections(ctx: DoctorContext) -> list[CheckResult]:
    """Integrations whose credentials did not verify."""
    return on_database(ctx, "ingest_rejections", ingest_rejections_reading)


__all__ = [
    "DOCTOR_CATEGORY",
    "FAST_BURN",
    "alert_history",
    "alert_history_reading",
    "ingest_payload_refusals",
    "ingest_payload_refusals_reading",
    "ingest_rejections",
    "ingest_rejections_reading",
    "ingest_to_page_seconds",
    "ingest_to_page_slo",
    "ingest_to_page_slo_reading",
    "slo_finding",
    "stuck_escalations",
    "stuck_escalations_reading",
    "stuck_pages",
    "stuck_pages_reading",
    "undelivered_pages",
    "undelivered_pages_reading",
]


async def rule_channels_reading(db: Database) -> CheckResult:
    """Page rules that message a contact method on a channel this deployment
    has not installed (row H1): that step of the page reaches nobody, and the
    only trace is a log line at paging time."""
    installed = list(channel_names())
    orphaned = (
        await ContactMethod.objects.using(db)
        .exclude(channel__in=installed)
        .values("id", "channel")
        .all()
    )
    channel_of = {int(row["id"]): str(row["channel"]) for row in orphaned}
    rules = (
        await PageRule.objects.using(db)
        .unscoped()
        .filter(contact_method_id__in=list(channel_of))
        .values("id", "user_id", "contact_method_id")
        .order_by("id")
        .all()
        if channel_of
        else []
    )
    if not rules:
        return check_result(
            "rule_channels",
            CheckStatus.PASS,
            "every page rule messages a channel that is installed "
            f"({', '.join(installed)})",
            metric_value="0",
        )
    missing = sorted({channel_of[int(r["contact_method_id"])] for r in rules})
    people = sorted({int(r["user_id"]) for r in rules})
    return check_result(
        "rule_channels",
        CheckStatus.FAIL,
        f"{len(rules)} page rule(s) of {len(people)} person(s) message a channel "
        f"nobody installed: {', '.join(missing)}",
        detail="\n".join(
            f"rule {r['id']}: user {r['user_id']}, contact method "
            f"{r['contact_method_id']} ({channel_of[int(r['contact_method_id'])]})"
            for r in rules[:20]
        ),
        hint="Install the channel's plugin (a hyperdjango.channels entry point) "
        "or move those rules to another contact method; `hyper doctor "
        "--category messaging` lists what is installed.",
        metric_value=str(len(rules)),
    )


def rule_channels(ctx: DoctorContext) -> list[CheckResult]:
    """No page rule messages a channel nobody installed."""
    return on_database(ctx, "rule_channels", rule_channels_reading)


async def alert_history_reading(db: Database) -> CheckResult:
    """The bound on an open alert's stored history (``alert_history_max``):
    a WARN when it cannot hold — the configured value does not exceed what one
    key can hold unsettled at the ingest ceiling, so a storm at the ceiling
    stores past it — and when an open alert stores more than it now (ingest
    past the ceiling: the in-memory rate limiter counts per replica, or an
    identity not yet settled)."""
    largest = (
        await Alert.objects.using(db)
        .unscoped()
        .filter(state__in=[AlertState.TRIGGERED, AlertState.ACKNOWLEDGED])
        .annotate(stored=F("event_count") - F("coalesced_count"))
        .order_by("-stored")
        .values("id", "stored")
        .first()
    )
    stored = 0 if largest is None else int(largest["stored"])
    unsettled = UNSETTLED_AT_CEILING + COMPACTION_KEPT_MAX
    problems = []
    if unsettled >= ALERT_HISTORY_MAX:
        problems.append(
            f"alert_history_max {ALERT_HISTORY_MAX} does not exceed the "
            f"{unsettled} events one key can hold unsettled at "
            f"ingest_ceiling_per_minute {INGEST_CEILING}: a storm at the "
            "ceiling stores past it"
        )
    if stored > ALERT_HISTORY_MAX and largest is not None:
        problems.append(
            f"open alert {largest['id']} stores {stored} events, past "
            f"alert_history_max {ALERT_HISTORY_MAX}"
        )
    if not problems:
        return check_result(
            "alert_history",
            CheckStatus.PASS,
            f"every open alert stores at most {ALERT_HISTORY_MAX} events "
            f"(largest: {stored}); the bound exceeds the {unsettled} one key can "
            "hold unsettled at the ingest ceiling",
            metric_value=str(stored),
        )
    return check_result(
        "alert_history",
        CheckStatus.WARN,
        "; ".join(problems),
        hint="Raise HYPERPAGER_ALERT_HISTORY_MAX above 10 x the ingest ceiling "
        "plus 6, or lower HYPERPAGER_INGEST_CEILING_PER_MINUTE; with several "
        "replicas count the ceiling cluster-wide (RATE_LIMIT_BACKEND=database).",
        metric_value=str(stored),
    )


def alert_history(ctx: DoctorContext) -> list[CheckResult]:
    """An open alert's stored history stays within its bound."""
    return on_database(ctx, "alert_history", alert_history_reading)
