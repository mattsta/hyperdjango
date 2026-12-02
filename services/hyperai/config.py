"""HyperAI site configuration — branding, the membership shape and rate tiers.

One frozen configuration object, loaded once at import through the framework's
site-config authority. Every field is overridable with ``HYPERAI_<FIELD>``
environment variables or an optional ``site.toml`` next to this module (env
beats TOML beats the defaults below). Framework settings — ``DATABASE_URL``,
``SESSION_SECRET``, ``ADMIN_SECRET`` — are read through ``get_setting`` and
never appear here.

The field worth reading is :attr:`HyperAIConfig.membership`. HyperAI is a
developer platform, so it runs ``multi``: an account is global, it gets a
personal organization the moment it signs up, and it may also belong to the
organizations it works for — the same person's keys, conversations, token
budget and bill are different in each. ``single`` turns the same code into an
organization-first product where a developer belongs to exactly one
organization and joins by invitation; nothing outside :meth:`org_policy`
branches on the value.

Usage:
    from services.hyperai.config import load_hyperai_config

    config = load_hyperai_config()
    policy = config.org_policy()
"""

from dataclasses import dataclass
from pathlib import Path

from hyperdjango.orgs import OrgPolicy, OrgShape
from hyperdjango.site_config import SiteConfig, load_site_config

MULTI = "multi"
"""A global account with a personal organization, plus any it is invited into."""

SINGLE = "single"
"""Exactly one organization per account, joined by invitation."""

MEMBERSHIP_SHAPES = (MULTI, SINGLE)
"""The only two values :attr:`HyperAIConfig.membership` may take."""


class HyperAIConfigError(ValueError):
    """The configuration names a shape this service cannot run."""


@dataclass(frozen=True)
class HyperAIConfig(SiteConfig):
    """Everything this deployment may choose, defaults included.

    Attributes:
        membership: ``"multi"`` or ``"single"`` — see the module docstring.
        rate_limit_window_seconds: Seconds in the tiered rate limiter's window.
        rate_limit_free / rate_limit_pro / rate_limit_enterprise: Requests per
            window granted by each plan's rate tier.
        demo_dir: Where the seed writes the demo organization key it mints
            (``tokens.json``, mode 0600) — the demo stand-in for a
            deployment's credential distribution. Demo-only.
    """

    name: str = "HyperAI"
    tagline: str = "Multi-conversation AI chat"

    # The organizational product shape.
    membership: str = MULTI

    # Plan rate tiers, fed to TieredRateLimitMiddleware.
    rate_limit_window_seconds: int = 60
    rate_limit_free: int = 300
    rate_limit_pro: int = 3000
    rate_limit_enterprise: int = 30000

    # Where the seed writes the demo API key it mints. Demo-only.
    demo_dir: str = str(Path(__file__).parent / ".demo")

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.membership not in MEMBERSHIP_SHAPES:
            raise HyperAIConfigError(
                f"HYPERAI_MEMBERSHIP={self.membership!r} is not a shape this "
                f"service runs; expected one of "
                f"{', '.join(repr(s) for s in MEMBERSHIP_SHAPES)}."
            )

    @property
    def is_single(self) -> bool:
        """True when this deployment is the organization-first product."""
        return self.membership == SINGLE

    def org_policy(self) -> OrgPolicy:
        """The organization policy this configuration selects.

        ``require_org`` stays False in both shapes: the sign-in, sign-up and
        health routes are reached by callers who have no organization yet, and
        every route that reads product data carries ``Require.org_member()`` or
        queries a ``TenantMixin`` model, both of which already refuse a request
        that resolved to nothing.
        """
        return OrgPolicy.preset(
            OrgShape.ORG_FIRST if self.is_single else OrgShape.WORKSPACES,
            require_org=False,
        )


def load_hyperai_config(config_path: Path | None = None) -> HyperAIConfig:
    """Load config from env vars + optional site.toml + defaults."""
    if config_path is None:
        default_path = Path(__file__).parent / "site.toml"
        if default_path.exists():
            config_path = default_path
    return load_site_config(HyperAIConfig, "HYPERAI", config_path)
