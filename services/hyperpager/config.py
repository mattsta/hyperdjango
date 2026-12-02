"""HyperPager site configuration — branding and the service's own knobs.

Values resolve from ``site.toml`` (copy ``site.toml.example``), then from
``HYPERPAGER_*`` environment variables, which win. The rate tiers are fed to
``TieredRateLimitMiddleware`` through the plans in ``app.py``; nothing else in
the service reads its environment.

Usage:
    from services.hyperpager.config import load_hyperpager_config

    config = load_hyperpager_config()
    app = HyperApp(site_config=config)
"""

from dataclasses import dataclass, field
from pathlib import Path

from hyperdjango.site_config import (
    SecretField,
    SiteConfig,
    ThemeColors,
    load_site_config,
)


@dataclass(frozen=True, slots=True)
class HyperPagerTheme(ThemeColors):
    """Operations palette — quiet surfaces, an alarm colour kept for alarms."""

    primary: str = "#0f766e"
    primary_dark: str = "#115e59"
    background: str = "#f5f7f8"
    surface: str = "#ffffff"
    text: str = "#0f172a"
    text_secondary: str = "#64748b"
    border: str = "#e2e8f0"
    success: str = "#15803d"
    warning: str = "#b45309"
    danger: str = "#b91c1c"
    link: str = "#0f766e"


@dataclass(frozen=True, slots=True)
class HyperPagerSiteConfig(SiteConfig):
    """Everything this deployment may choose, defaults included.

    Each field's docstring is the published configuration reference
    (``scripts/gen_hyperpager_reference.py`` renders it into the README):
    what it does, its unit and its range.
    """

    name: str = "HyperPager"
    """The product name the pages, titles and messages show."""
    tagline: str = "On-call, incidents and escalation"
    """The line under the name on the sign-in page."""
    footer_text: str = "Powered by HyperDjango"
    """The pages' footer."""
    theme: HyperPagerTheme = field(default_factory=HyperPagerTheme)
    """The colour palette (``[theme]`` in ``site.toml``)."""
    font_family: str = "Inter, system-ui, sans-serif"
    """The pages' CSS font stack."""
    base_font_size: str = "15px"
    """The pages' base CSS font size."""

    public_url: str = ""
    """The address people reach this deployment at (``https://pager.example``),
    for the acknowledge / resolve links in a page's messages; empty: the
    messages carry no links, and chat posts no Acknowledge / Resolve
    buttons."""

    ingest_ceiling_per_minute: int = 6000
    """Events one service may send per minute before ingest answers 429 with
    Retry-After — the hard ceiling past which a storm is refused, not
    recorded. Counted by the platform's rate limiter: per replica with the
    in-memory backend, cluster-wide with ``RATE_LIMIT_BACKEND=database``."""

    alert_history_max: int = 65536
    """The most events one open alert stores (``events.ALERT_HISTORY_MAX``).
    Past it the alert's SETTLED events — those no later event can order
    before — are compacted: deleted but for the few a refold reads, and
    counted on the alert (``coalesced_count``). An event stays unsettled for
    up to ten minutes after it is received (a source timestamp five minutes
    ahead, then the five-minute skew bound), so at the ingest ceiling one key
    holds up to ``10 × ingest_ceiling_per_minute`` unsettled events (60,000 at
    the default) that no compaction may touch: the bound holds only above
    that (plus the six a compaction keeps), which the doctor's
    ``pager/alert_history`` checks. The default is that, plus a compaction
    batch, rounded up to a power of two — about 64 MB of rows per alert in
    the worst storm (~1 KB an event with its decision trace), against an
    unbounded history before. 64 to 1,048,576 (refused at boot otherwise)."""

    rate_limit_window_seconds: int = 60
    """Seconds in the tiered rate limiter's window."""
    rate_limit_free: int = 1200
    """Requests per window the ``free`` plan's rate tier grants."""
    rate_limit_team: int = 60000
    """Requests per window the ``team`` plan's rate tier grants. Event ingest
    is the traffic that matters here, and a monitoring system in an alert
    storm is exactly the caller that must not be throttled into losing the
    storm — the team tier is sized for it."""

    origin_hops_max: int = 3
    """How many automated moves may lead to an event before it is the end of
    a loop: an event whose ``Hyper-Origin`` chain is this long is
    recorded and folded into its alert, suppressed, and publishes nothing —
    so an automation that answers a webhook with an event cannot page
    forever. 1 to 16; rules see the count as ``event.hops`` and may stop
    sooner."""

    manager_url: str = ""
    """A HyperManager hub every transition is announced to as a change record
    (``pager/<org>/<subject>/<id>``); empty: none is (nothing is written to
    the change feed)."""

    manager_token: str = SecretField()
    """The hub credential of an identity with a publish grant on ``pager/``."""

    i10_budget_ms: int = 100
    """I10: ingest → first page enqueued, at most this many milliseconds (1
    to 60,000). Set from the first measurement of the path (OPERATIONS.md
    "Scale"): p99 83.3 ms at 4 concurrent intakes on a 10-core host, the
    bound with ~20 % headroom, on a histogram bucket edge
    (``hyperdjango_pager_ingest_to_page_seconds`` has one at 0.1 s). Every
    intake that pages is counted within or over it
    (``hyperdjango_pager_i10_intakes_total``)."""

    i10_objective_per_mille: int = 990
    """The share of paging intakes I10 promises within budget, per mille
    (990: 99 %; 1 to 999); the doctor's burn rate is the share over budget
    against the 1 − objective the SLO allows."""

    dashboard_streams_per_person: int = 4
    """Live dashboard streams (``/incidents/events``) one person holds open
    at once on a replica (at least 1); one more is refused (``refused``
    event)."""

    dashboard_stream_worker_reserve: int = 8
    """Worker threads a replica never gives to dashboard streams — an open
    stream holds one for as long as it is open, and ingest, the one-time
    links and the probes must always find one. A replica serves at most its
    resolved worker count less this many streams (at least 1)."""

    dashboard_reauthorize_seconds: int = 30
    """Seconds between an open dashboard stream's re-checks of its session and
    membership (over 0, at most 3600): one whose session ended or whose
    membership was removed ends within this, however many hints it is
    carrying."""

    i10_min_sample: int = 20
    """The fewest paging intakes in an hour the doctor judges I10's burn
    from (1 to 10,000); with fewer it reports them and passes no verdict."""


def load_hyperpager_config(config_path: Path | None = None) -> HyperPagerSiteConfig:
    """Load the configuration from ``site.toml`` + ``HYPERPAGER_*`` + defaults."""
    if config_path is None:
        default_path = Path(__file__).parent / "site.toml"
        if default_path.exists():
            config_path = default_path
    return load_site_config(HyperPagerSiteConfig, "HYPERPAGER", config_path)
