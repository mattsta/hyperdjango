"""HyperTicket site configuration — branding, theming, and the membership shape.

Two kinds of choice live here. Most are cosmetic: the name, palette and labels a
white-label deployment overrides. One is structural —
:attr:`HyperTicketSiteConfig.membership` — and decides how an account relates to
the organizations it works for:

``HYPERTICKET_MEMBERSHIP=single`` (default)
    A helpdesk is organization-first. An account belongs to exactly one
    organization, arrives by invitation, and never switches. This is what a
    support desk is: the people who answer Acme's tickets work at Acme.

``HYPERTICKET_MEMBERSHIP=multi``
    An account may belong to several organizations — the contractor who staffs
    two helpdesks, or an outsourced support provider. The active organization is
    chosen at sign-in from the organization the login form names, and a request
    may select another membership through the organization header. Rows stay
    isolated either way: the resolver only ever scopes a request to an
    organization the caller is a verified member of.

Nothing else in the service branches on it. ``app.py`` turns this one string
into an ``OrgPolicy``; the models, guards, templates and admin are shape-
agnostic.

Values resolve from ``site.toml`` (copy ``site.toml.example``), then from
``HYPERTICKET_*`` environment variables, which win.

Usage:
    from services.hyperticket.config import load_hyperticket_config

    config = load_hyperticket_config()
    app = HyperApp(site_config=config)

    # Or with a custom TOML:
    config = load_hyperticket_config(Path("my_brand.toml"))
"""

from dataclasses import dataclass, field
from pathlib import Path

from hyperdjango.site_config import SiteConfig, ThemeColors, load_site_config

SINGLE = "single"
"""Exactly one organization per account, by invitation, no switching."""

MULTI = "multi"
"""An account may work for several organizations and select between them."""

MEMBERSHIP_SHAPES = (SINGLE, MULTI)
"""The only two values :attr:`HyperTicketSiteConfig.membership` may take."""


class HyperTicketConfigError(ValueError):
    """The configuration names a shape or a value this service cannot run."""


@dataclass(frozen=True, slots=True)
class HyperTicketTheme(ThemeColors):
    """Professional support-desk color palette."""

    primary: str = "#1a73e8"
    primary_dark: str = "#1557b0"
    background: str = "#f8f9fa"
    surface: str = "#ffffff"
    text: str = "#202124"
    text_secondary: str = "#6b7280"
    border: str = "#e5e7eb"
    success: str = "#22c55e"
    warning: str = "#f59e0b"
    danger: str = "#dc2626"
    link: str = "#1a73e8"
    header_bg: str = "#1a73e8"
    header_text: str = "#ffffff"


@dataclass(frozen=True, slots=True)
class PortalLabels:
    """Customer-facing portal label strings."""

    welcome_message: str = "Welcome to the Support Portal"
    submit_label: str = "Submit a Request"
    empty_tickets: str = "You have no open requests."


@dataclass(frozen=True, slots=True)
class DashboardLabels:
    """Agent dashboard label strings."""

    total_tickets: str = "Total Tickets"
    open_tickets: str = "Open Tickets"
    unassigned: str = "Unassigned"
    sla_compliance: str = "SLA Compliance"


@dataclass(frozen=True, slots=True)
class HyperTicketSiteConfig(SiteConfig):
    """Full HyperTicket configuration.

    All defaults match current hardcoded values -- deploying without
    a config file produces the exact same appearance.
    """

    name: str = "HyperTicket"
    tagline: str = ""
    logo_icon: str = ""
    logo_url: str = ""
    favicon_url: str = ""
    footer_text: str = "Powered by HyperDjango"
    theme: HyperTicketTheme = field(default_factory=HyperTicketTheme)
    font_family: str = "Inter, system-ui, sans-serif"
    base_font_size: str = "14px"

    # Labels
    portal_labels: PortalLabels = field(default_factory=PortalLabels)
    dashboard_labels: DashboardLabels = field(default_factory=DashboardLabels)

    # The membership shape. See the module docstring.
    membership: str = SINGLE

    # Plan rate tiers, fed to TieredRateLimitMiddleware. Which tier an
    # organization gets is its plan's rate_tier, so a request's ceiling follows
    # the subscription with no group lookup.
    rate_limit_window_seconds: int = 60
    rate_limit_starter: int = 120
    rate_limit_professional: int = 1200
    rate_limit_enterprise: int = 12000

    # Security
    security_contact_email: str = "security@example.com"

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.membership not in MEMBERSHIP_SHAPES:
            raise HyperTicketConfigError(
                f"HYPERTICKET_MEMBERSHIP={self.membership!r} is not a shape this "
                f"service runs; expected one of "
                f"{', '.join(repr(s) for s in MEMBERSHIP_SHAPES)}."
            )

    @property
    def is_multi(self) -> bool:
        """True when an account may work for several organizations."""
        return self.membership == MULTI


def load_hyperticket_config(config_path: Path | None = None) -> HyperTicketSiteConfig:
    """Load HyperTicket config from TOML + env vars + defaults.

    If no ``config_path`` is given, looks for ``site.toml`` in the
    hyperticket service directory.
    """
    if config_path is None:
        default_path = Path(__file__).parent / "site.toml"
        if default_path.exists():
            config_path = default_path
    return load_site_config(HyperTicketSiteConfig, "HYPERTICKET", config_path)
