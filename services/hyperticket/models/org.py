"""Per-organization configuration rows.

The organization itself is :class:`hyperdjango.orgs.Organization` — the
framework's membership root — and an organization id is the ``tenant_id`` every
``TenantMixin`` model here scopes by. What lives in this module is the part that
is genuinely HyperTicket's: how one helpdesk behaves (:class:`OrgSettings`) and
how it looks (:class:`TenantTheme`). The keys machine callers authenticate with
are the platform's :class:`hyperdjango.orgs.keys.OrgAPIKey`.

Plans are not here either. They are declared in code in
:mod:`services.hyperticket.plans` and bound to an organization by a framework
``SubscriptionPeriod``, so a limit has one definition and one enforcement path.

Usage:
    from services.hyperticket.models import OrgSettings, TenantTheme

    # Inside a request, already scoped to the caller's organization:
    settings = await OrgSettings.objects.first()
"""

from hyperdjango.enums import Enum
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Index, Model
from hyperdjango.site_config import CSSColor, CSSStylesheet, CSSValue
from hyperdjango.tenancy import TenantMixin
from hyperdjango.types import JSONValue


class AssignmentStrategy(Enum):
    """How a new ticket finds an owner when nobody assigned it."""

    ROUND_ROBIN = "round_robin"
    SKILL_BASED = "skill_based"
    MANUAL = "manual"


# ---------------------------------------------------------------------------
# OrgSettings — per-organization business configuration
# ---------------------------------------------------------------------------


class OrgSettings(TenantMixin, TimestampMixin, Model):
    """Per-organization business rules: business hours, custom fields, routing.

    One row per organization, keyed by the organization id through
    ``TenantMixin`` — the settings of a helpdesk, not of a user.
    """

    class Meta:
        table = "ht_org_settings"
        indexes = [
            Index(fields=("tenant_id",), unique=True),
        ]

    id: int = Field(primary_key=True, auto=True)
    # Opening hours by weekday: {"mon": ["09:00", "17:00"], ...}; a day that
    # is missing is closed, and an empty document means the SLA default.
    business_hours: dict[str, list[str]] = Field(default_factory=dict)
    # Non-working dates, "YYYY-MM-DD".
    holidays: list[str] = Field(default_factory=list)
    timezone: str = Field(default="UTC")
    # The organization's ticket fields: [{"name": ..., "type": ..., ...}, ...].
    custom_fields_schema: list[dict[str, JSONValue]] = Field(default_factory=list)
    default_sla_policy_id: int = Field(default=0)
    auto_assignment_strategy: AssignmentStrategy = Field(
        default=AssignmentStrategy.ROUND_ROBIN
    )


# ---------------------------------------------------------------------------
# TenantTheme — per-organization visual identity
# ---------------------------------------------------------------------------


class TenantTheme(TenantMixin, TimestampMixin, Model):
    """Per-organization branding: colors, typography, logo, CSS, email blocks.

    Portal, agent UI, and email rendering overlay these values onto the site
    configuration, so one deployment serves each organization its own skin.
    """

    class Meta:
        table = "ht_tenant_themes"
        indexes = [
            Index(fields=("tenant_id",), unique=True),
        ]

    id: int = Field(primary_key=True, auto=True)
    # Brand identity
    logo_url: str = Field(default="")
    favicon_url: str = Field(default="")
    company_name_display: str = Field(default="")  # rendered in UI header
    # Color palette. Every colour, font and the stylesheet below is rendered
    # into a <style> element through the site configuration, so each is held
    # to the site configuration's own grammar here, where it is written (the
    # validation engine runs these at construction and at every write — the
    # admin's included). A value the render would refuse, or would emit as
    # rules of its own, never reaches a row.
    primary_color: CSSColor = Field(default="#1a73e8")
    secondary_color: CSSColor = Field(default="#f8f9fa")
    accent_color: CSSColor = Field(default="#34a853")
    text_color: CSSColor = Field(default="#202124")
    background_color: CSSColor = Field(default="#ffffff")
    header_background: CSSColor = Field(default="#1a73e8")
    header_text_color: CSSColor = Field(default="#ffffff")
    # Typography
    font_family: CSSValue = Field(default="Inter, system-ui, sans-serif")
    heading_font_family: CSSValue = Field(default="")  # empty = same as font_family
    # Custom CSS, written into the portal <head> (site_config's declared
    # tenant-stylesheet subset: no fetches, no at-rules but @media, no `<`).
    custom_css: CSSStylesheet = Field(default="")
    # Email templates
    email_header_html: str = Field(default="")
    email_footer_html: str = Field(default="")
    email_accent_color: CSSColor = Field(default="#1a73e8")
    # Portal customization
    portal_welcome_message: str = Field(default="How can we help?")
    portal_submit_label: str = Field(default="Submit a request")
