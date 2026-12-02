"""
SLA Engine — business-hours-aware deadline calculation, pause/resume, breach detection.

Walks forward through business minutes, skipping weekends, holidays,
and hours outside the configured business window. Business hours are the
organization's wall clock: "09:00" on a Monday is 09:00 in its zone, stepped
day by day through :meth:`hyperdjango.civil.ZoneClock.at_or_after` — so a
window keeps its local hours across a daylight-saving change, and a holiday
is a local date.

Usage:
    engine = SLAEngine()
    deadline = engine.calculate_deadline(
        start=utc_now(),
        business_minutes=240,
        business_hours={"mon": ["09:00", "17:00"], "tue": ["09:00", "17:00"], ...},
        holidays=["2026-01-01", "2026-12-25"],
        timezone="America/New_York",
    )
"""

from datetime import date, datetime, timedelta

from hyperdjango.civil import utc_instant, zone_clock
from hyperdjango.clock import utc_now
from hyperdjango.tenancy import get_tenant
from hyperdjango.timedeltas import delta_seconds

from ..models import (
    OrgSettings,
    PriorityConfig,
    SLAInstance,
    SLAPolicy,
    Ticket,
)

# Day name mapping: Python weekday (0=Monday) → business_hours key
_DAY_NAMES = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]

# Default business hours (Mon-Fri 9-17) if org has none configured
_DEFAULT_BUSINESS_HOURS: frozendict[str, list[str]] = frozendict(
    {
        "mon": ["09:00", "17:00"],
        "tue": ["09:00", "17:00"],
        "wed": ["09:00", "17:00"],
        "thu": ["09:00", "17:00"],
        "fri": ["09:00", "17:00"],
    }
)

#: How many consecutive local days may pass without a minute of business time
#: before the walk refuses: a configuration whose every day is closed or a
#: holiday has no deadline, and a year of them is past any real calendar.
_MAX_CLOSED_DAYS = 366

_ONE_DAY = timedelta(days=1)


def _wall_at(day: date, hhmm: str) -> datetime:
    """The naive wall clock ``hhmm`` ("HH:MM") reads on ``day``."""
    hour, minute = map(int, hhmm.split(":"))
    return datetime(day.year, day.month, day.day, hour, minute)


class SLAEngine:
    """Business-hours-aware SLA deadline calculator."""

    def calculate_deadline(
        self,
        start: datetime,
        business_minutes: int,
        business_hours: dict[str, list[str]],
        holidays: list[str],
        timezone: str = "UTC",
    ) -> datetime:
        """Walk forward through business minutes, skipping non-work time.

        Days, opening hours and holidays are read on the wall clock of
        ``timezone``: each local date's window opens and closes at the first
        instant its wall clock reads the configured time
        (:meth:`~hyperdjango.civil.ZoneClock.at_or_after`), so across a
        daylight-saving change 09:00 stays 09:00 local and the day's minutes
        are the minutes that elapse between its open and close.

        Args:
            start: Start instant (aware; a naive one is refused).
            business_minutes: Number of business minutes to add.
            business_hours: {"mon": ["09:00", "17:00"], ...} in the zone's wall
                clock. Missing day = closed.
            holidays: Local dates "YYYY-MM-DD" that are non-working days.
            timezone: IANA zone name the business hours and holidays are read in.

        Returns:
            Target deadline instant (UTC).

        Raises:
            ValueError: ``start`` is naive, ``timezone`` names no zone, or
                :data:`_MAX_CLOSED_DAYS` consecutive days pass with no business
                time (the configuration has no deadline).
        """
        if business_minutes <= 0:
            return start

        if not business_hours:
            business_hours = _DEFAULT_BUSINESS_HOURS

        clock = zone_clock(timezone)
        holiday_set = frozenset(holidays)
        remaining = timedelta(minutes=business_minutes)
        current = utc_instant(start, "SLA start")
        day = clock.wall(current).date()
        closed_days = 0

        while True:
            day_hours = business_hours.get(_DAY_NAMES[day.weekday()])
            if (
                day_hours is not None
                and len(day_hours) >= 2
                and day.isoformat() not in holiday_set
            ):
                day_open = clock.at_or_after(_wall_at(day, day_hours[0]))
                day_close = clock.at_or_after(_wall_at(day, day_hours[1]))
                if current < day_open:
                    current = day_open
                if current < day_close:
                    available = day_close - current
                    if remaining <= available:
                        return current + remaining
                    remaining -= available
                    closed_days = -1
            closed_days += 1
            if closed_days >= _MAX_CLOSED_DAYS:
                raise ValueError(
                    f"no business time in {_MAX_CLOSED_DAYS} consecutive days "
                    f"from {day.isoformat()} in {timezone}: the business hours "
                    "and holidays leave nothing to count"
                )
            day = day + _ONE_DAY
            next_midnight = clock.midnight(day)
            if current < next_midnight:
                current = next_midnight

    async def create_instance(self, ticket: Ticket) -> SLAInstance | None:
        """Create an SLAInstance for a ticket based on matching SLA policy.

        Resolves the policy, calculates deadlines using org business hours,
        applies priority multiplier.
        """
        tenant = get_tenant()
        if tenant is None:
            return None

        # Find matching SLA policy
        policy = None
        if ticket.sla_policy_id:
            policy = await SLAPolicy.objects.filter(id=ticket.sla_policy_id).first()
        if policy is None:
            policy = await SLAPolicy.objects.filter(is_default=True).first()
        if policy is None:
            return None

        # Load org settings for business hours
        settings = await OrgSettings.objects.first()
        business_hours = _DEFAULT_BUSINESS_HOURS
        holidays: list[str] = []
        timezone = "UTC"
        if settings:
            business_hours = settings.business_hours or _DEFAULT_BUSINESS_HOURS
            holidays = settings.holidays
            timezone = settings.timezone or "UTC"

        # Get priority multiplier
        priority = await PriorityConfig.objects.filter(id=ticket.priority_id).first()
        multiplier = priority.sla_multiplier if priority else 1.0

        priority_slug = priority.slug if priority else "normal"

        # Direct field lookup by priority slug (no getattr — all fields known)
        response_map: dict[str, int] = {
            "critical": policy.first_response_critical,
            "high": policy.first_response_high,
            "normal": policy.first_response_normal,
            "low": policy.first_response_low,
        }
        resolution_map: dict[str, int] = {
            "critical": policy.resolution_critical,
            "high": policy.resolution_high,
            "normal": policy.resolution_normal,
            "low": policy.resolution_low,
        }

        response_minutes = int(
            response_map.get(priority_slug, policy.first_response_normal) * multiplier
        )
        resolution_minutes = int(
            resolution_map.get(priority_slug, policy.resolution_normal) * multiplier
        )

        now = utc_now()
        response_target = self.calculate_deadline(
            now, response_minutes, business_hours, holidays, timezone
        )
        resolution_target = self.calculate_deadline(
            now, resolution_minutes, business_hours, holidays, timezone
        )

        instance = SLAInstance(
            tenant_id=tenant.tenant_id,
            ticket_id=ticket.id,
            sla_policy_id=policy.id,
            first_response_target=response_target,
            resolution_target=resolution_target,
        )
        await instance.save()
        return instance

    async def pause(self, sla_instance: SLAInstance) -> None:
        """Pause SLA clock (ticket enters 'Waiting' state)."""
        now = utc_now()
        await SLAInstance.objects.filter(id=sla_instance.id).update(paused_at=now)

    async def resume(self, sla_instance: SLAInstance) -> None:
        """Resume SLA clock. Extend deadlines by paused duration."""
        if not sla_instance.paused_at:
            return

        now = utc_now()
        paused_at = utc_instant(sla_instance.paused_at, "SLA paused_at")

        paused_seconds = delta_seconds(now - paused_at)
        paused_minutes = int(paused_seconds / 60)
        extension = timedelta(minutes=paused_minutes)

        # Extend deadlines — compute new targets from current values + extension
        if sla_instance.first_response_target:
            sla_instance.first_response_target = (
                sla_instance.first_response_target + extension
            )
        if sla_instance.resolution_target:
            sla_instance.resolution_target = sla_instance.resolution_target + extension
        sla_instance.paused_duration_minutes = (
            sla_instance.paused_duration_minutes or 0
        ) + paused_minutes
        sla_instance.paused_at = now
        await sla_instance.save()

    async def check_breach(self, sla_instance: SLAInstance) -> bool:
        """Check if SLA is breached (called by cron task).

        Returns True if newly breached.
        """
        if sla_instance.breached:
            return False

        now = utc_now()

        # Check first response
        if sla_instance.first_response_met == -1 and sla_instance.first_response_target:
            target = utc_instant(
                sla_instance.first_response_target, "SLA first_response_target"
            )
            if now > target:
                await SLAInstance.objects.filter(id=sla_instance.id).update(
                    first_response_met=0, breached=True
                )
                return True

        # Check resolution
        if sla_instance.resolution_met == -1 and sla_instance.resolution_target:
            target = utc_instant(
                sla_instance.resolution_target, "SLA resolution_target"
            )
            if now > target:
                await SLAInstance.objects.filter(id=sla_instance.id).update(
                    resolution_met=0, breached=True
                )
                return True

        return False


# Module-level singleton
sla_engine = SLAEngine()
