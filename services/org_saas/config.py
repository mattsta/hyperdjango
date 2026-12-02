"""OrgSaaS site configuration — branding, and the one flag that picks the shape.

The interesting field is :attr:`OrgSaasSiteConfig.membership`. It is the whole
difference between the two products this one codebase runs as:

``ORG_SAAS_MEMBERSHIP=multi``
    A GitHub-shaped workspace product. Anyone may sign up, everyone gets a
    personal organization, a user may belong to any number of organizations and
    switches between them per session or per request.

``ORG_SAAS_MEMBERSHIP=single``
    An organization-first SaaS. Users arrive by invitation only, belong to
    exactly one organization, and never switch.

Nothing else in the service branches on it: ``app.py`` turns this one string
into an :class:`~hyperdjango.orgs.OrgPolicy` and hands it to
``install_organizations``, and the models, routes, templates and admin are
policy-agnostic.

Values resolve from ``site.toml`` (copy ``site.toml.example``), then from
``ORG_SAAS_*`` environment variables, which win.

Usage:
    from services.org_saas.config import load_org_saas_config

    config = load_org_saas_config()
    app = HyperApp(site_config=config)
"""

from dataclasses import dataclass, field
from pathlib import Path

from hyperdjango.site_config import SiteConfig, ThemeColors, load_site_config

MULTI = "multi"
"""Many organizations per user, open signup, personal organizations, switching."""

SINGLE = "single"
"""Exactly one organization per user, invitation-only, no switching."""

MEMBERSHIP_SHAPES = (MULTI, SINGLE)
"""The only two values :attr:`OrgSaasSiteConfig.membership` may take."""


class OrgSaasConfigError(ValueError):
    """The configuration names a shape or a value this service cannot run."""


@dataclass(frozen=True, slots=True)
class OrgSaasTheme(ThemeColors):
    """Workspace palette — calm surfaces, one strong accent."""

    primary: str = "#4f46e5"
    primary_dark: str = "#4338ca"
    background: str = "#f6f7fb"
    surface: str = "#ffffff"
    text: str = "#111827"
    text_secondary: str = "#6b7280"
    border: str = "#e5e7eb"
    success: str = "#16a34a"
    warning: str = "#d97706"
    danger: str = "#dc2626"
    link: str = "#4f46e5"


@dataclass(frozen=True, slots=True)
class OrgSaasSiteConfig(SiteConfig):
    """Everything this deployment may choose, defaults included.

    Attributes:
        membership: ``"multi"`` or ``"single"`` — the product shape. See the
            module docstring.
        rate_limit_window_seconds: Seconds in the tiered rate limiter's window.
        rate_limit_free / rate_limit_team / rate_limit_business: Requests per
            window granted by each plan's rate tier.
    """

    name: str = "OrgSaaS"
    tagline: str = "Workspaces, members and plans"
    footer_text: str = "Powered by HyperDjango"
    theme: OrgSaasTheme = field(default_factory=OrgSaasTheme)
    font_family: str = "Inter, system-ui, sans-serif"
    base_font_size: str = "15px"

    # The product shape.
    membership: str = MULTI

    # Plan rate tiers, fed to TieredRateLimitMiddleware.
    rate_limit_window_seconds: int = 60
    rate_limit_free: int = 600
    rate_limit_team: int = 6000
    rate_limit_business: int = 60000

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.membership not in MEMBERSHIP_SHAPES:
            raise OrgSaasConfigError(
                f"ORG_SAAS_MEMBERSHIP={self.membership!r} is not a shape this "
                f"service runs; expected one of "
                f"{', '.join(repr(s) for s in MEMBERSHIP_SHAPES)}."
            )

    @property
    def is_single(self) -> bool:
        """True when this deployment is the organization-first product."""
        return self.membership == SINGLE


def load_org_saas_config(config_path: Path | None = None) -> OrgSaasSiteConfig:
    """Load the configuration from ``site.toml`` + ``ORG_SAAS_*`` + defaults."""
    if config_path is None:
        default_path = Path(__file__).parent / "site.toml"
        if default_path.exists():
            config_path = default_path
    return load_site_config(OrgSaasSiteConfig, "ORG_SAAS", config_path)
