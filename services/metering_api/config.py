"""Metering API site configuration — branding, the membership shape and the limiter.

One frozen configuration object, loaded once at import through the framework's
site-config authority: ``METERING_API_<FIELD>`` environment variables beat an
optional ``site.toml`` next to this module, which beats the defaults below.
Framework settings (``DATABASE_URL``, ``SESSION_SECRET``, ``ADMIN_SECRET``, the
secrets its API keys are signed under) are read through ``get_setting`` and
never appear here.

:attr:`MeteringSiteConfig.membership` is ``single``, and unlike HyperAI that is
the product rather than a default worth flipping. This service is a metered API
sold to a company: a person's account exists to act inside the organization
that is billed for it, there is nothing to switch between, and there is no
"personal" usage to keep apart from work usage. Organization-first also makes
the interesting claim testable — with exactly one organization per person, a
member's spend can only ever land in the organization that pays for it, which
is what the shared quota binds. ``multi`` remains expressible for a deployment
that resells the same API to independent teams sharing one login.

Usage:
    from services.metering_api.config import load_metering_config

    config = load_metering_config()
    policy = config.org_policy()
"""

from dataclasses import dataclass
from pathlib import Path

from hyperdjango.orgs import OrgPolicy, OrgShape, SignupMode
from hyperdjango.site_config import SiteConfig, load_site_config

SINGLE = "single"
"""One organization per account, joined by invitation. The product."""

MULTI = "multi"
"""Many organizations per account, for a deployment that resells the API."""

MEMBERSHIP_SHAPES = (SINGLE, MULTI)


class MeteringConfigError(ValueError):
    """The configuration names a shape this service cannot run."""


@dataclass(frozen=True)
class MeteringSiteConfig(SiteConfig):
    """Everything this deployment may choose, defaults included.

    Attributes:
        membership: ``"single"`` (the product) or ``"multi"``.
        rate_limit_requests / rate_limit_window_seconds / rate_limit_policy: the
            per-minute request limiter whose IETF ``RateLimit`` headers every
            response carries. Deliberately flat rather than plan-driven: what a
            plan buys here is a monthly token allowance, enforced by metering,
            and a second plan-shaped limit on request rate would be a second
            authority saying what a subscription is worth.
    """

    name: str = "Metering API"
    tagline: str = "Metered completions, quotas and IETF rate limits"

    membership: str = SINGLE

    rate_limit_requests: int = 60
    rate_limit_window_seconds: int = 60
    rate_limit_policy: str = "api-minute"

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.membership not in MEMBERSHIP_SHAPES:
            raise MeteringConfigError(
                f"METERING_API_MEMBERSHIP={self.membership!r} is not a shape "
                f"this service runs; expected one of "
                f"{', '.join(repr(s) for s in MEMBERSHIP_SHAPES)}."
            )

    @property
    def is_single(self) -> bool:
        """True when an account belongs to exactly one organization."""
        return self.membership == SINGLE

    def org_policy(self) -> OrgPolicy:
        """The organization policy this configuration selects.

        ``require_org`` is False so that signing in, the health check and the
        invitation routes stay reachable for an account that has not joined
        anything yet; every route that meters or reports carries
        ``Require.org_member()``, which refuses such a caller anyway.
        """
        return OrgPolicy.preset(
            OrgShape.for_membership(self.membership),
            # Accounts are invited in both shapes, so none gets a personal
            # organization of its own.
            signup=SignupMode.INVITE,
            personal_org=False,
            require_org=False,
        )


def load_metering_config(config_path: Path | None = None) -> MeteringSiteConfig:
    """Load config from env vars + optional site.toml + defaults."""
    if config_path is None:
        default_path = Path(__file__).parent / "site.toml"
        if default_path.exists():
            config_path = default_path
    return load_site_config(MeteringSiteConfig, "METERING_API", config_path)
