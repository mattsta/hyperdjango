"""Multi-Tenant SaaS site configuration.

Everything this service needs to know that is not a framework setting lives
here: branding and the organizational product shape. Framework settings
(``DATABASE_URL``, ``SESSION_SECRET``, the secrets its API keys are signed
under, ...) are read through ``get_setting`` and never appear in this file.

Values resolve from environment variables (``MULTI_TENANT_*``), then
``site.toml`` next to this module, then the defaults below.

Usage:
    from services.multi_tenant.config import load_multi_tenant_config

    config = load_multi_tenant_config()
    policy = config.org_policy()
"""

from dataclasses import dataclass, field
from pathlib import Path

from hyperdjango.orgs import OrgPolicy, OrgShape, SignupMode
from hyperdjango.site_config import SiteConfig, ThemeColors, load_site_config


@dataclass(frozen=True, slots=True)
class MultiTenantTheme(ThemeColors):
    """Project-management palette."""

    primary: str = "#4f46e5"
    primary_dark: str = "#3730a3"
    background: str = "#f8fafc"
    surface: str = "#ffffff"
    text: str = "#0f172a"
    link: str = "#4f46e5"


@dataclass(frozen=True, slots=True)
class MultiTenantSiteConfig(SiteConfig):
    """Configuration for the multi-tenant project-management SaaS.

    ``membership_mode`` is the one field that changes the product shape:
    ``"single"`` gives an organization-first SaaS where an account belongs to
    exactly one organization, and ``"multi"`` lets one account belong to
    several and switch between them. Everything else in the service is
    policy-agnostic, so both shapes run from this same code with
    ``MULTI_TENANT_MEMBERSHIP_MODE=multi``.
    """

    name: str = "Multi-Tenant SaaS"
    tagline: str = "Projects and tasks, isolated per organization"
    footer_text: str = "Powered by HyperDjango"
    theme: MultiTenantTheme = field(default_factory=MultiTenantTheme)

    # Organizational product shape.
    membership_mode: str = "single"
    signup_mode: str = "invite"
    allow_org_switch: bool = True
    # An authenticated caller with no organization resolves to no tenant rather
    # than being refused outright: tenant-scoped models fail closed (they match
    # zero rows without a tenant) and every organization route carries
    # ``Require.org_member()``, so the caller still reads nothing — while the
    # cross-organization operator routes, whose caller deliberately belongs to
    # no organization, remain reachable.
    require_org: bool = False
    org_header: str = "x-org-id"

    # Rate limiting.
    rate_limit_requests: int = 120
    rate_limit_window_seconds: int = 60

    def org_policy(self) -> OrgPolicy:
        """The organization policy this configuration selects."""
        return OrgPolicy.preset(
            OrgShape.for_membership(self.membership_mode),
            signup=SignupMode(self.signup_mode),
            personal_org=False,
            require_org=self.require_org,
            allow_switch=self.allow_org_switch,
            header=self.org_header,
            # Accounts here are provisioned by each tenant's administrators
            # (the organization-first shape), so adding one is enrolment, not
            # a stranger's account being claimed.
            direct_add=True,
        )


def load_multi_tenant_config(
    config_path: Path | None = None,
) -> MultiTenantSiteConfig:
    """Load the configuration from env vars, ``site.toml`` and the defaults."""
    if config_path is None:
        default_path = Path(__file__).parent / "site.toml"
        if default_path.exists():
            config_path = default_path
    return load_site_config(MultiTenantSiteConfig, "MULTI_TENANT", config_path)
