"""How a page reaches each person (plan row B7).

A person's ``PageRule`` rows say, per urgency, which of their verified
contact methods (``hyperdjango.messaging.ContactMethod``) is messaged and how
many minutes after the page: push at once, a text two minutes later, a call
at five. ``QuietHours`` are the hours of their week (in their zone) when a
LOW-urgency page waits until they end; a high-urgency page never waits.

The names avoid "notification": the platform owns that word
(``hyperdjango.notifications``; gate ``test_no_service_notification_models``).

One writer, :mod:`services.hyperpager.paging`.
"""

from typing import ClassVar

from hyperdjango.auth.user import User
from hyperdjango.messaging import ContactMethod
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.tenancy import TenantKind, TenantMixin
from hyperdjango.windows import MINUTES_PER_WEEK
from services.hyperpager.models.incidents import Urgency
from services.hyperpager.models.schedules import ZONE_KEY_MAX

PAGING_WRITER = "services.hyperpager.paging"
"""The one module that writes page rules and quiet hours."""

RULE_DELAY_MAX_MINUTES = 60
MAX_RULES_PER_URGENCY = 10
MAX_QUIET_SPANS = 14


class PageRule(TenantMixin, TimestampMixin, Model):
    """Message ``contact_method_id`` ``delay_minutes`` after a page of
    ``urgency``."""

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    class Meta:
        table = "hp_page_rules"
        write_authority = PAGING_WRITER
        unique_together = [
            ("tenant_id", "user_id", "urgency", "contact_method_id", "delay_minutes")
        ]

    id: int = Field(primary_key=True, auto=True)
    user_id: int = Field(foreign_key=User, on_delete="CASCADE", index=True)
    urgency: Urgency = Field()
    contact_method_id: int = Field(foreign_key=ContactMethod, on_delete="CASCADE")
    delay_minutes: int = Field(default=0, ge=0, le=RULE_DELAY_MAX_MINUTES)


class QuietHours(TenantMixin, TimestampMixin, Model):
    """A person's quiet hours in one organization: the zone their spans are
    read in."""

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    class Meta:
        table = "hp_quiet_hours"
        write_authority = PAGING_WRITER
        unique_together = [("tenant_id", "user_id")]

    id: int = Field(primary_key=True, auto=True)
    user_id: int = Field(foreign_key=User, on_delete="CASCADE")
    zone: str = Field(min_length=1, max_length=ZONE_KEY_MAX)


class QuietSpan(TenantMixin, TimestampMixin, Model):
    """One span of the local week (Monday 00:00 = minute 0) that is quiet."""

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    class Meta:
        table = "hp_quiet_spans"
        write_authority = PAGING_WRITER

    id: int = Field(primary_key=True, auto=True)
    quiet_hours_id: int = Field(foreign_key=QuietHours, on_delete="CASCADE", index=True)
    start_minute: int = Field(ge=0, le=MINUTES_PER_WEEK - 1)
    end_minute: int = Field(ge=0, le=MINUTES_PER_WEEK - 1)
