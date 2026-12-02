"""Doctor checks: will the people an escalation pages be there? (plan row A8)

``pager/coverage`` — every schedule an escalation level targets, across
organizations, laid out over the next :data:`COVERAGE_CHECK_DAYS` days by the
exact checker (``oncall.coverage``): a WARN naming each schedule with a gap
and its first one — a page in that gap reaches nobody through the schedule,
only the policy's fallback.

``pager/unreachable_people`` — the people an escalation can page (user
targets, the members of targeted teams, the members of targeted schedules'
layers in force over the same days, and their overrides' people) who have no
verified contact method: a WARN naming them — their pages reach their inbox
and nothing else.

``pager/zone_database`` — which IANA zone database this process resolves
with (``zoneinfo`` reads ``TZPATH`` before the ``tzdata`` package) and its
version: a WARN when the package installed beside it carries another
version, because a replica without the system database resolves with the
package — two replicas answering who is on call at one instant differently
(I3).
"""

import zoneinfo
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import tzdata

from hyperdjango.auth.user import User
from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.doctor import CheckResult, CheckStatus, DoctorContext
from hyperdjango.messaging import ContactMethod
from hyperdjango.orgs import org_context
from services.hyperpager.checks import DOCTOR_CATEGORY, SHOWN, check_result, on_database
from services.hyperpager.models.escalation import EscalationTarget, TargetKind
from services.hyperpager.models.schedules import (
    LayerMember,
    Override,
    Schedule,
    ScheduleLayer,
)
from services.hyperpager.models.teams import TeamMember
from services.hyperpager.oncall import coverage, load_definition

COVERAGE_CHECK_DAYS = 7
"""How far ahead the coverage and reachability readings look."""

_ZONE_PROBE = "UTC"
"""A zone every IANA database holds: where it is found is where every zone is."""


@dataclass(frozen=True, slots=True)
class ZoneDatabase:
    """The zone database this process resolves with, and the package's."""

    source: str
    version: str
    package_version: str


def _directory_version(directory: Path) -> str:
    """The IANA release a system zone directory states (``+VERSION``, or the
    first line of ``tzdata.zi``: ``# version 2026b``); "" when it states none."""
    stated = directory / "+VERSION"
    if stated.is_file():
        return stated.read_text(encoding="ascii", errors="replace").strip()[:32]
    compiled = directory / "tzdata.zi"
    if compiled.is_file():
        with compiled.open(encoding="ascii", errors="replace") as handle:
            words = handle.readline().split()
        if len(words) >= 3 and words[1] == "version":
            return words[2][:32]
    return ""


def zone_database() -> ZoneDatabase:
    """Where ``zoneinfo`` finds its zones — the first ``TZPATH`` directory
    holding them, else the ``tzdata`` package — and the versions stated."""
    for entry in zoneinfo.TZPATH:
        directory = Path(entry)
        if (directory / _ZONE_PROBE).is_file():
            return ZoneDatabase(
                f"system {directory}",
                _directory_version(directory),
                tzdata.IANA_VERSION,
            )
    return ZoneDatabase("tzdata package", tzdata.IANA_VERSION, tzdata.IANA_VERSION)


def zone_database_check(ctx: DoctorContext) -> list[CheckResult]:
    """The zone database identity, flagged when two sources disagree."""
    found = zone_database()
    identity = f"{found.source}, IANA {found.version or 'version not stated'}"
    if found.version and found.version.split("-")[0] != found.package_version:
        return [
            check_result(
                "zone_database",
                CheckStatus.WARN,
                f"zones resolve from {identity}; the tzdata package here is "
                f"{found.package_version}",
                hint="A replica without that system database resolves with the "
                "package's release, and the two can answer one instant "
                "differently. Make every replica read the same one: "
                "PYTHONTZPATH='' (the package) or the same system tzdata.",
                metric_value=found.version,
            )
        ]
    return [
        check_result(
            "zone_database",
            CheckStatus.PASS,
            f"zones resolve from {identity}",
            metric_value=found.version,
        )
    ]


async def _targets(db: Database) -> list[EscalationTarget]:
    return (
        await EscalationTarget.objects.unscoped()
        .using(db)
        .only("tenant_id", "kind", "schedule_id", "user_id", "team_id")
        .all()
    )


async def coverage_reading(
    db: Database, *, at: datetime | None = None, days: int = COVERAGE_CHECK_DAYS
) -> CheckResult:
    """The targeted schedules with a gap in the next ``days`` days."""
    now = at if at is not None else utc_now()
    end = now + timedelta(days=days)
    targeted = sorted(
        {
            t.schedule_id
            for t in await _targets(db)
            if t.kind is TargetKind.SCHEDULE and t.schedule_id is not None
        }
    )
    if not targeted:
        return check_result(
            "coverage", CheckStatus.PASS, "no escalation level targets a schedule"
        )
    schedules = (
        await Schedule.objects.unscoped()
        .using(db)
        .filter(id__in=targeted)
        .order_by("id")
        .all()
    )
    gapped: list[str] = []
    for schedule in schedules:
        with org_context(schedule.tenant_id):
            definition = await load_definition(schedule.id, now, end, db=db)
        report = coverage(definition, now, end)
        if report.gaps:
            first = report.gaps[0]
            gapped.append(
                f"{schedule.name!r} (#{schedule.id}) from {first.start.isoformat()} "
                f"to {first.end.isoformat()}"
            )
    if not gapped:
        return check_result(
            "coverage",
            CheckStatus.PASS,
            f"{len(schedules)} targeted schedule(s) cover the next {days} day(s)",
            metric_value="0",
        )
    return check_result(
        "coverage",
        CheckStatus.WARN,
        f"{len(gapped)} targeted schedule(s) leave nobody on call in the next "
        f"{days} day(s): " + "; ".join(gapped[:SHOWN]),
        hint="A page in a gap reaches nobody through that schedule — only the "
        "policy's fallback. Add a layer or an override over the gap, or publish "
        "the schedule (POST /api/schedules/{id}/publish) so a gap is refused.",
        metric_value=str(len(gapped)),
    )


async def unreachable_people_reading(
    db: Database, *, at: datetime | None = None, days: int = COVERAGE_CHECK_DAYS
) -> CheckResult:
    """The people an escalation can page with no verified contact method."""
    now = at if at is not None else utc_now()
    end = now + timedelta(days=days)
    targets = await _targets(db)
    people = {t.user_id for t in targets if t.user_id is not None}
    teams = sorted({t.team_id for t in targets if t.team_id is not None})
    schedules = sorted({t.schedule_id for t in targets if t.schedule_id is not None})
    if teams:
        people |= {
            m.user_id
            for m in await TeamMember.objects.unscoped()
            .using(db)
            .filter(team_id__in=teams)
            .only("user_id")
            .all()
        }
    if schedules:
        layers = [
            layer.id
            for layer in await ScheduleLayer.objects.unscoped()
            .using(db)
            .filter(schedule_id__in=schedules)
            .overlapping(now, end)
            .only("id")
            .all()
        ]
        if layers:
            people |= {
                m.user_id
                for m in await LayerMember.objects.unscoped()
                .using(db)
                .filter(layer_id__in=layers)
                .only("user_id")
                .all()
            }
        people |= {
            o.user_id
            for o in await Override.objects.unscoped()
            .using(db)
            .filter(schedule_id__in=schedules)
            .overlapping(now, end)
            .only("user_id")
            .all()
        }
    if not people:
        return check_result(
            "unreachable_people", CheckStatus.PASS, "no escalation pages anybody yet"
        )
    reachable = {
        c.user_id
        for c in await ContactMethod.objects.using(db)
        .filter(user_id__in=sorted(people), verified_at__isnull=False)
        .only("user_id")
        .all()
    }
    missing = sorted(people - reachable)
    if not missing:
        return check_result(
            "unreachable_people",
            CheckStatus.PASS,
            f"all {len(people)} people an escalation can page have a verified "
            "contact method",
            metric_value="0",
        )
    names = [
        u.username
        for u in await User.objects.using(db)
        .filter(id__in=missing[:SHOWN])
        .order_by("username")
        .only("username")
        .all()
    ]
    return check_result(
        "unreachable_people",
        CheckStatus.WARN,
        f"{len(missing)} of {len(people)} people an escalation can page have no "
        f"verified contact method: {', '.join(names)}",
        hint="Their pages reach only their inbox. Each adds a contact method "
        "(POST /api/me/contacts), asks for its code (POST "
        "/api/me/contacts/{id}/verify) and confirms it (POST "
        "/api/me/contacts/{id}/confirm).",
        metric_value=str(len(missing)),
    )


def coverage_check(ctx: DoctorContext) -> list[CheckResult]:
    """Targeted schedules with a gap ahead."""
    return on_database(ctx, "coverage", coverage_reading)


def unreachable_people_check(ctx: DoctorContext) -> list[CheckResult]:
    """People an escalation pages who cannot be reached but by inbox."""
    return on_database(ctx, "unreachable_people", unreachable_people_reading)


__all__ = [
    "COVERAGE_CHECK_DAYS",
    "DOCTOR_CATEGORY",
    "ZoneDatabase",
    "coverage_check",
    "coverage_reading",
    "unreachable_people_check",
    "unreachable_people_reading",
    "zone_database",
    "zone_database_check",
]
