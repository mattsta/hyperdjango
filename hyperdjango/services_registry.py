"""Declarative registry of the bundled services — ONE source of truth.

Every machine-readable fact about a bundled service lives here: its app import
path, its seed function, the port ``hyper service run`` binds it on, the secrets
it refuses to boot without, the companion services it needs, and the extra
environment it expects. Prose in ``services/<name>/README.md`` explains a
service; this module *defines* it.

Why it lives in ``hyperdjango/`` and not in ``services/`` or ``scripts/``:

* the ``hyper service`` CLI verb lives in :mod:`hyperdjango.cli`, so the registry
  must be importable without putting the repo root on ``sys.path`` (``services``
  is a repo-local package, not a package the framework can rely on importing);
* ``scripts/e2e_helper.py`` also consumes it, and ``scripts/`` is not importable
  from ``hyperdjango`` — the dependency only points one way if the registry sits
  on the framework side;
* it imports nothing but the standard library, so ``hyper service list`` pays
  none of the ~105 ms subsystem-import cost the CLI deliberately defers.

Ports
-----
``hyper service run`` binds inside :data:`SERVICE_PORT_BLOCK` (8600-8699). That
block is deliberately disjoint from:

* ``scripts/e2e_helper.TEST_PORTS`` (the 18000-19999 band) — the e2e suite's reserved
  ports, so a developer running a service never collides with a test run;
* the framework's default dev port (8000) and the Linux ephemeral range
  (32768-60999), which ``hyper doctor``'s ``ephemeral_port_overlap`` check
  guards against.

Runtime state
-------------
Services that keep on-disk demo state (minted tokens, KEK files) get a
per-service ``services/<name>/.runtime/`` directory, referenced from
:class:`EnvVar` values via the ``{runtime}`` placeholder. Generated signing
secrets are persisted to ``services/<name>/.env.local``. Both paths are
gitignored.
"""

from dataclasses import dataclass, field
from pathlib import Path

from hyperdjango.appload import DEFAULT_APP_VARIABLE, split_import_path

# Repo-local services tree. ``hyperdjango/`` and ``services/`` are siblings under
# the repository root, which is how the editable install is laid out.
SERVICES_ROOT = Path(__file__).resolve().parent.parent / "services"

# The contiguous port block owned by ``hyper service run``. See module docstring
# for why this block and not another.
SERVICE_PORT_BLOCK = range(8600, 8700)

# Placeholder substituted with a service's ``.runtime/`` directory in EnvVar
# values. Spelled once so the CLI and the tests agree on it.
RUNTIME_PLACEHOLDER = "{runtime}"


class UnknownServiceError(LookupError):
    """Raised for a name that is not a registered service."""


@dataclass(frozen=True, slots=True)
class SecretRequirement:
    """A signing secret a service refuses to boot without.

    ``generated=True`` means ``hyper service run`` can mint a stable random
    value and persist it. ``generated=False`` means only a human can supply it
    (an external service credential); the CLI reports it and stops rather than
    inventing a value that cannot possibly work.
    """

    env_var: str
    min_length: int
    purpose: str
    generated: bool = True


@dataclass(frozen=True, slots=True)
class EnvVar:
    """A static environment entry. ``value`` may embed :data:`RUNTIME_PLACEHOLDER`."""

    name: str
    value: str


@dataclass(frozen=True, slots=True)
class CompanionToken:
    """An env var whose value is a token minted by a companion service's seed.

    The companion's seed writes ``tokens.json`` into its runtime directory;
    ``token_key`` selects one identity from it. This is the out-of-band
    credential handoff a real deployment pipeline would perform.
    """

    env_var: str
    companion: str
    token_key: str


@dataclass(frozen=True, slots=True)
class CompanionUrl:
    """An env var that must carry a companion's base URL at launch time.

    Resolved from the port the companion actually bound rather than declared as
    a literal, so the URL and the running service can never desync.
    """

    env_var: str
    companion: str


@dataclass(frozen=True, slots=True)
class ExposedPath:
    """A file a service's seed writes that its dependants are handed by path.

    Declared on the service that WRITES it (HyperSecret's namespace KEK, which
    a consumer decrypts with): a dependant names what it needs through a
    :class:`CompanionPath`, never where the companion keeps it. ``path`` is
    relative to the service's ``runtime_dir``, like ``tokens_file``.
    """

    name: str
    path: str
    description: str = ""


@dataclass(frozen=True, slots=True)
class CompanionPath:
    """An env var that must carry the absolute path of a file a companion
    exposes (the companion's :class:`ExposedPath` named ``exposed``)."""

    env_var: str
    companion: str
    exposed: str


@dataclass(frozen=True, slots=True)
class ServiceProcess:
    """A long-running process a service runs beside its app.

    A job system's worker fleet, its scheduler, its monitor: work the app's
    request threads must not do, which the service is not whole without.
    ``command`` is a console script installed in this environment and
    ``args`` its arguments (each may embed :data:`RUNTIME_PLACEHOLDER`) --
    usually ``hyper`` and a plugin's command words (``("jobs", "worker",
    ...)``), the commands an installed package registers. The
    process gets the service's composed environment -- its own
    ``DATABASE_URL`` among it -- so it reaches the same database as the app.
    ``hyper service run`` starts it once the app is ready and stops it with
    everything else.
    """

    name: str
    command: str
    args: tuple[str, ...] = ()
    description: str = ""

    def argv_args(self, runtime: str) -> tuple[str, ...]:
        """``args`` with :data:`RUNTIME_PLACEHOLDER` expanded to ``runtime``."""
        return tuple(arg.replace(RUNTIME_PLACEHOLDER, runtime) for arg in self.args)

    @property
    def program(self) -> str:
        """What the process runs, without its options: the command and the
        words before the first option (``hyper jobs worker``)."""
        words: list[str] = []
        for arg in self.args:
            if arg.startswith("-"):
                break
            words.append(arg)
        return " ".join([self.command, *words])


@dataclass(frozen=True, slots=True)
class PrestartStep:
    """A one-shot command a service runs before its app starts.

    It runs once the service's companions are serving (and its own tables
    exist), and exits before the app is started: the deployment step a
    pipeline performs between bringing up a dependency and its consumer --
    live_config publishing the storefront's keys into HyperSecret.

    Its environment is the ambient one plus ONLY the bindings it declares
    here -- never the app's secrets -- and none of its bindings reach the app.
    A step that needs a credential the app must never hold (HyperSecret's
    ``operator:admin``) declares it here, and the app's own bindings stay
    least-privilege. ``command`` is a console script installed in this
    environment and ``args`` its arguments (each may embed
    :data:`RUNTIME_PLACEHOLDER`). It must be idempotent: ``hyper service run``
    runs it on every start, an installed unit on every boot.
    """

    name: str
    command: str
    args: tuple[str, ...] = ()
    description: str = ""
    companion_tokens: tuple[CompanionToken, ...] = ()
    companion_urls: tuple[CompanionUrl, ...] = ()
    companion_paths: tuple[CompanionPath, ...] = ()

    def argv_args(self, runtime: str) -> tuple[str, ...]:
        """``args`` with :data:`RUNTIME_PLACEHOLDER` expanded to ``runtime``."""
        return tuple(arg.replace(RUNTIME_PLACEHOLDER, runtime) for arg in self.args)

    @property
    def companions(self) -> tuple[str, ...]:
        """Every companion the step's bindings name, in declaration order."""
        named = [
            *(b.companion for b in self.companion_tokens),
            *(b.companion for b in self.companion_urls),
            *(b.companion for b in self.companion_paths),
        ]
        return tuple(dict.fromkeys(named))


@dataclass(frozen=True, slots=True)
class Service:
    """Everything needed to take one bundled service from nothing to serving."""

    name: str
    app_path: str
    description: str
    port: int
    tags: tuple[str, ...]
    seed_path: str | None = None
    needs_database: bool = True
    secrets: tuple[SecretRequirement, ...] = ()
    extra_env: tuple[EnvVar, ...] = ()
    companions: tuple[str, ...] = ()
    # The companions this service runs WITHOUT (a subset of ``companions``):
    # what it sends them is durable and they are optional, so their outage must
    # not stop it. An installed unit ``Wants=`` such a companion (started with
    # it, ordered after it) instead of ``Requires=`` it (stopped with it).
    soft_companions: tuple[str, ...] = ()
    companion_tokens: tuple[CompanionToken, ...] = ()
    companion_urls: tuple[CompanionUrl, ...] = ()
    companion_paths: tuple[CompanionPath, ...] = ()
    # Where this service's seed writes its minted identity tokens, relative to
    # ``runtime_dir``. Declared rather than guessed: the seed writes into the
    # service's DEMO_DIR, which is a SUBDIRECTORY of the runtime dir, so a
    # naive ``runtime_dir / "tokens.json"`` looks in the wrong place.
    tokens_file: str = "tokens.json"
    # The files this service's seed writes that its dependants are handed by
    # path (ExposedPath; a dependant binds one with a CompanionPath).
    exposes: tuple[ExposedPath, ...] = ()
    # One-shot commands run once the companions are serving and before the
    # app starts (see PrestartStep).
    prestart: tuple[PrestartStep, ...] = ()
    # The long-running processes this service runs beside its app (see
    # ServiceProcess), started after the app is ready.
    processes: tuple[ServiceProcess, ...] = ()
    notes: str = ""

    @property
    def directory(self) -> Path:
        """The service's source directory."""
        return SERVICES_ROOT / self.name

    @property
    def module(self) -> str:
        """The importable module half of ``app_path``."""
        return split_import_path(self.app_path, default=DEFAULT_APP_VARIABLE).module

    @property
    def attribute(self) -> str:
        """The ``HyperApp`` attribute half of ``app_path``."""
        return split_import_path(self.app_path, default=DEFAULT_APP_VARIABLE).attribute

    @property
    def runtime_dir(self) -> Path:
        """Gitignored per-service scratch for demo state (tokens, KEKs)."""
        return self.directory / ".runtime"

    @property
    def tokens_path(self) -> Path:
        """Absolute path to the ``tokens.json`` this service's seed writes."""
        return self.runtime_dir / self.tokens_file

    def exposed_file(self, name: str) -> Path:
        """Absolute path of the file this service exposes as ``name``.

        A name the service does not expose is refused naming what it does;
        :func:`audit_registry` holds every declared binding to a real one.
        """
        for exposed in self.exposes:
            if exposed.name == name:
                return self.runtime_dir / exposed.path
        offered = ", ".join(e.name for e in self.exposes) or "nothing"
        raise LookupError(f"{self.name} exposes no {name!r} (it exposes {offered})")

    @property
    def env_file(self) -> Path:
        """Gitignored per-service file holding generated secrets."""
        return self.directory / ".env.local"

    @property
    def database_name(self) -> str:
        """Dedicated database so two services never share a schema."""
        return f"hyper_service_{self.name}"

    @property
    def generated_secrets(self) -> tuple[SecretRequirement, ...]:
        return tuple(s for s in self.secrets if s.generated)

    @property
    def supplied_secrets(self) -> tuple[SecretRequirement, ...]:
        """Secrets only a human can provide (external service credentials)."""
        return tuple(s for s in self.secrets if not s.generated)

    def resolved_env(self) -> tuple[EnvVar, ...]:
        """``extra_env`` with :data:`RUNTIME_PLACEHOLDER` expanded."""
        runtime = str(self.runtime_dir)
        return tuple(
            EnvVar(v.name, v.value.replace(RUNTIME_PLACEHOLDER, runtime))
            for v in self.extra_env
        )


# ── Shared secret requirements ───────────────────────────────────────────────
# HyperSecret and HyperManager both call ``require_setting(..., min_length=32)``
# at import time and refuse to boot without these. The same values MUST reach
# the `hyper setup` seed process and the server process — seed-minted identity
# tokens are signed with a key derived from SECRET_KEY and will not verify
# otherwise.

_SECRET_KEY = SecretRequirement(
    env_var="HYPER_SECRET_KEY",
    min_length=32,
    purpose=(
        "app session signing and the seeded identity tokens' key — setup and "
        "server must share it (require_setting, fail-closed at boot)"
    ),
)
_ADMIN_SECRET = SecretRequirement(
    env_var="HYPER_ADMIN_SECRET",
    min_length=32,
    purpose="HyperAdmin panel signing (require_setting, fail-closed at boot)",
)

_VAULT_SECRETS = (_SECRET_KEY, _ADMIN_SECRET)


_REGISTRY: tuple[Service, ...] = (
    Service(
        name="benchmark_app",
        app_path="services.benchmark_app.app:app",
        description="Minimal routes for load testing raw Zig HTTP throughput.",
        port=8601,
        tags=("benchmark", "http", "no-db"),
        needs_database=False,
    ),
    Service(
        name="blog_platform",
        app_path="services.blog_platform.app:app",
        seed_path="services.blog_platform.seed:run",
        description="Multi-language blog: XML sitemaps, RSS/Atom feeds, i18n.",
        port=8602,
        tags=("sitemaps", "feeds", "i18n", "rest", "admin"),
    ),
    Service(
        name="bookstore_api",
        app_path="services.bookstore_api.app:app",
        seed_path="services.bookstore_api.seed:run",
        description=(
            "Full REST API: ModelViewSet, serializers, pagination, "
            "filtering, caching, nested routers."
        ),
        port=8603,
        tags=("rest", "openapi", "caching", "admin", "telemetry"),
    ),
    Service(
        name="cms_lite",
        app_path="services.cms_lite.app:app",
        seed_path="services.cms_lite.seed:run",
        description="Lightweight CMS: URL redirects and flat pages.",
        port=8604,
        tags=("cms", "redirects", "flatpages", "admin"),
    ),
    Service(
        name="content_hub",
        app_path="services.content_hub.app:app",
        seed_path="services.content_hub.seed:run",
        description=(
            "CMS with Q objects, OneToOneField, single-table inheritance, "
            "HyperAdmin custom actions."
        ),
        port=8605,
        tags=("orm", "sti", "admin"),
    ),
    Service(
        name="deployment",
        app_path="services.deployment.app:app",
        seed_path="services.deployment.seed:run",
        description=(
            "Production deployment reference: systemd, nginx, health probes, "
            "settings-driven config, platform accounts with a staff role."
        ),
        port=8606,
        tags=("deployment", "systemd", "health", "auth"),
        notes=(
            "No open registration: accounts are provisioned by the operator "
            "(`hyper createsuperuser`, or the seed's admin and operator). "
            "services/deployment/env.example lists the settings it reads."
        ),
    ),
    Service(
        name="forms_demo",
        app_path="services.forms_demo.app:app",
        seed_path="services.forms_demo.seed:run",
        description=(
            "Form + ModelForm validation, cross-field clean(), file uploads, "
            "server-rendered HTML; a registration form that creates a platform "
            "account, staff-only ticket queue."
        ),
        port=8607,
        tags=("forms", "validation", "uploads", "auth", "rbac"),
        # Uploads go to the configured storage; keep them in the service's
        # own gitignored scratch rather than an "uploads" dir in the cwd.
        extra_env=(EnvVar("HYPER_MEDIA_ROOT", f"{RUNTIME_PLACEHOLDER}/media"),),
        notes=(
            "Sign in at /auth/login as admin (HYPER_ADMIN_PASSWORD) to read the "
            "staff-only ticket queue at /tickets."
        ),
    ),
    Service(
        name="full_stack",
        app_path="services.full_stack.app:app",
        seed_path="services.full_stack.seed:run",
        description=(
            "Reference scaffold: project/task manager with session auth, "
            "templates, CRUD, JSON API, HyperAdmin."
        ),
        port=8608,
        tags=("full-stack", "auth", "templates", "admin"),
    ),
    Service(
        name="hello",
        app_path="services.hello.app:app",
        description="The simplest app — two routes, no database, no middleware.",
        port=8609,
        tags=("starter", "no-db"),
        needs_database=False,
    ),
    Service(
        name="hyperai",
        app_path="services.hyperai.app:app",
        seed_path="services.hyperai.seed:run",
        description=(
            "Organization-owned AI chat on platform accounts: org API keys, plans "
            "with metered token allowances, usage rollup and cost, SSE streaming, "
            "OpenAI-compatible endpoint."
        ),
        port=8610,
        tags=(
            "organizations",
            "metering",
            "pricing",
            "sse",
            "api-keys",
            "rate-limit",
            "admin",
            "auth",
        ),
        notes=(
            "Log in, then switch into a shared organization "
            "(POST /api/orgs/{slug}/switch); HYPERAI_MEMBERSHIP=single runs the "
            "invitation-only shape."
        ),
    ),
    Service(
        name="hypermanager",
        app_path="services.hypermanager.app:app",
        seed_path="services.hypermanager.seed:run",
        description=(
            "Change-notification hub: producers publish metadata-only change "
            "records, subscribers watch a live feed."
        ),
        port=8611,
        tags=("change-feed", "websocket", "rbac", "admin", "secrets"),
        secrets=_VAULT_SECRETS,
        extra_env=(
            EnvVar("HYPERMANAGER_DEMO_DIR", f"{RUNTIME_PLACEHOLDER}/manager_demo"),
        ),
        tokens_file="manager_demo/tokens.json",
    ),
    Service(
        name="hypernews",
        app_path="services.hypernews.app:app",
        seed_path="services.hypernews.seed:run",
        description=(
            "Community platform: multi-forum, threaded comments, karma voting, "
            "eigenvector ring detection, HTMX."
        ),
        port=8612,
        tags=("community", "voting", "htmx", "auth", "admin"),
        notes=(
            "One seed, seed:run: platform accounts with their member records, "
            "trust tiers, forums and sample posts, and ensure_admin_user() so "
            "the admin panel works. The e2e suites seed with it too."
        ),
    ),
    Service(
        name="hyperpager",
        app_path="services.hyperpager.app:app",
        seed_path="services.hyperpager.seed:run",
        description=(
            "On-call and incident response: schedules, events to incidents, "
            "escalation with deadlines, notification, integrations in and out."
        ),
        port=8627,
        tags=("on-call", "incidents", "organizations", "plans", "admin"),
        notes=(
            "Seeds the Acme Operations organization on the team plan with three "
            "responders (maya owns it; tom joined by invitation, ines added by "
            "the operator) and ensure_admin_user() for the admin panel. Every "
            "transition is announced to the HyperManager companion as a change "
            "record under pager/<org>/."
        ),
        companions=("hypermanager",),
        # The change feed is a durable outbox HyperPager drains when it can: a
        # HyperManager outage delays announcements, it never stops paging.
        soft_companions=("hypermanager",),
        companion_tokens=(
            CompanionToken(
                env_var="HYPERPAGER_MANAGER_TOKEN",
                companion="hypermanager",
                token_key="producer:hyperpager",
            ),
        ),
        companion_urls=(
            CompanionUrl(env_var="HYPERPAGER_MANAGER_URL", companion="hypermanager"),
        ),
    ),
    Service(
        name="hypersecret",
        app_path="services.hypersecret.app:app",
        seed_path="services.hypersecret.seed:run",
        description=(
            "Self-hosted secret manager: envelope encryption, service identities, "
            "live rotation nudges via HyperManager."
        ),
        port=8613,
        tags=("secrets", "crypto", "change-feed", "admin", "mtls"),
        secrets=_VAULT_SECRETS,
        extra_env=(
            EnvVar("HYPERSECRET_DEMO_DIR", f"{RUNTIME_PLACEHOLDER}/secret_demo"),
            EnvVar("HYPERSECRET_ROTATION_SWEEP_INTERVAL_SECONDS", "5"),
        ),
        companions=("hypermanager",),
        companion_tokens=(
            CompanionToken(
                env_var="HYPERSECRET_MANAGER_TOKEN",
                companion="hypermanager",
                token_key="producer:hypersecret",
            ),
        ),
        companion_urls=(
            CompanionUrl(env_var="HYPERSECRET_MANAGER_URL", companion="hypermanager"),
        ),
        tokens_file="secret_demo/tokens.json",
        # The seed writes one KEK file per namespace into its demo dir; the
        # consumer of prod/api decrypts client-side with that one.
        exposes=(
            ExposedPath(
                "prod-api.kek",
                "secret_demo/prod-api.kek",
                "the prod/api namespace master key (KEK), handed out of band to "
                "that namespace's consumers and its operator",
            ),
        ),
    ),
    Service(
        name="hyperticket",
        app_path="services.hyperticket.app:app",
        seed_path="services.hyperticket.seed:run",
        description=(
            "Multi-organization SaaS helpdesk on the organizations layer: "
            "membership-verified tenancy, per-org roles, code-declared plans with "
            "metered quotas, Decimal pricing, verified org API keys, SLA, realtime."
        ),
        port=8614,
        tags=("organizations", "multi-tenant", "plans", "metering", "htmx", "admin"),
        # Attachments go to the configured storage; keep them in the service's
        # own gitignored scratch rather than an "uploads" dir in the cwd.
        extra_env=(EnvVar("HYPER_MEDIA_ROOT", f"{RUNTIME_PLACEHOLDER}/media"),),
    ),
    Service(
        name="live_config",
        app_path="services.live_config.app:app",
        description=(
            "Three-service mesh: a storefront converges on a rotated key live, "
            "no restart (HyperSecret -> HyperManager -> Storefront)."
        ),
        port=8615,
        tags=("mesh", "live-config", "change-feed", "meta-service"),
        needs_database=False,
        secrets=(
            SecretRequirement(
                env_var="HYPER_SECRET_KEY",
                min_length=32,
                purpose=(
                    "the storefront's app signing key (it signs nothing it "
                    "persists; DEBUG off refuses to boot without one)"
                ),
            ),
        ),
        companions=("hypersecret", "hypermanager"),
        # The storefront's own credentials are least-privilege: READ on prod/api
        # and SUBSCRIBE on secrets/prod/. The operator credential the key
        # publication needs is the prestart step's alone.
        companion_tokens=(
            CompanionToken(
                env_var="LIVE_CONFIG_HYPERSECRET_TOKEN",
                companion="hypersecret",
                token_key="service:prod-api",
            ),
            CompanionToken(
                env_var="LIVE_CONFIG_MANAGER_TOKEN",
                companion="hypermanager",
                token_key="service:platform-api",
            ),
        ),
        companion_urls=(
            CompanionUrl(
                env_var="LIVE_CONFIG_HYPERSECRET_URL", companion="hypersecret"
            ),
            CompanionUrl(env_var="LIVE_CONFIG_MANAGER_URL", companion="hypermanager"),
        ),
        companion_paths=(
            CompanionPath(
                env_var="LIVE_CONFIG_KEK_FILE",
                companion="hypersecret",
                exposed="prod-api.kek",
            ),
        ),
        prestart=(
            PrestartStep(
                name="provision-keys",
                command="python",
                args=("-m", "services.live_config.provision_keys"),
                description=(
                    "Publishes the storefront's keys into prod/api as the "
                    "operator; a key already at its value is left alone."
                ),
                companion_tokens=(
                    CompanionToken(
                        env_var="HYPERSECRET_TOKEN",
                        companion="hypersecret",
                        token_key="operator:admin",
                    ),
                ),
                companion_urls=(
                    CompanionUrl(env_var="HYPERSECRET_URL", companion="hypersecret"),
                ),
                companion_paths=(
                    CompanionPath(
                        env_var="HYPERSECRET_KEK_FILE",
                        companion="hypersecret",
                        exposed="prod-api.kek",
                    ),
                ),
            ),
        ),
        notes=(
            "Owns no tables: its companions do. A rotation propagates live -- "
            "with the mesh up, `uv run python -m services.live_config.demo` "
            "rotates stripe_pk_live and watches the storefront converge."
        ),
    ),
    Service(
        name="marketplace",
        app_path="services.marketplace.app:app",
        seed_path="services.marketplace.seed:run",
        description=(
            "LLM inference marketplace: a platform catalog, provider "
            "organizations' listings and offers versioned in time (one offer "
            "per listing, mode and tier at an instant, held by the database), "
            "rate cards chosen by local time of week, the offer index and "
            "exact quotes; key-authenticated requests frozen on a snapshot "
            "with the contract in force, router usage (an estimate is only "
            "held), and a rater writing balanced append-only lines across "
            "customer receivable, provider payable and platform take; one "
            "predicate matcher for offers, access rules and phased prices "
            "(output-phase overrides priced at rating), a metric catalog "
            "that quarantines unknown usage codes while the known ones rate, "
            "and the settlement clock: provider reports supersede the "
            "provisional trailer before a contract deadline (one reversal "
            "bundle), a scheduled job makes usage final at it and meters it, "
            "and a later report opens an issue the operator decides; batch "
            "jobs sold on a second, batch-mode offer with its own card, each "
            "item a frozen request that completes or expires at the job's "
            "window billed nothing, the job's state derived from its items, "
            "and quota pools per mode so a batch never spends the realtime "
            "pool; named quota plans put in force per organization, key, "
            "listing or offer and admitted in one decision (a 429 names the "
            "most specific full bucket, with IETF RateLimit headers); "
            "reserved concurrency sold from a deployment's declared seats, "
            "priced on the offer's card, billed balanced, never "
            "oversubscribed; unreported realtime requests failing at "
            "their deadline to free their place; funded discounts — "
            "promotions (percent or fixed, scoped to an offer, listing or "
            "customer, stacking by stated rules) and customer riders, each "
            "funded by the platform (promo_expense) or the provider, frozen "
            "at accept, the take on list or discounted, every request still "
            "balanced; a batch job's settlement announced to the "
            "customer organization's own signed webhook endpoints; and "
            "settlement: issues any party opens on a request, a batch or a "
            "statement line (one decider per move, an answer deadline that "
            "escalates, each state announced to both parties), monthly "
            "settlement periods per currency whose close issues the "
            "customers' invoices, the providers' settlements and the "
            "platform's book from the same lines, reconciled to zero and "
            "append-only (a later correction lands in the next period), and "
            "a contract's dispute reserve held from the provider's payable "
            "at a close and applied or released by postings once the "
            "period's dispute window has ended. A rate card is a uniform "
            "list of per-metric prices in any unit of the metric's "
            "dimension, with a billing granularity (hyperdjango.units, "
            "hyperdjango.metrics_catalog — no metric special, tokens "
            "included): input, cached input, content and reasoning output "
            "tokens each at its own price, characters per 1K rounded up, "
            "audio per minute billed per started second, the router's "
            "measured request time per GPU-second — each its own rated, "
            "spread-checked, discounted and stated line, metered on one "
            "usage meter whose dimensions are the metric codes; a sum priced "
            "beside its parts is refused as double billing, and a "
            "quarantined metric code the operator maps into the catalog "
            "re-rates every request that carried it on its frozen card. A "
            "provider and customer portal renders the same verbs as pages — "
            "listings, offers and cards, promotions, capacity, payable, "
            "quotes, requests, batches, quotas, issues by the decider rules, "
            "statements per period and currency, webhook endpoints — every "
            "form posting to the verb it names."
        ),
        port=8626,
        tags=(
            "organizations",
            "marketplace",
            "pricing",
            "intervals",
            "rbac",
            "htmx",
            "admin",
        ),
        notes=(
            "Providers pat (acme) and gil (globex) hold the publisher role; "
            "cara (initech) is a customer. acme's llama offer charges a peak "
            "card on weekdays 09:00-17:00 New York time and an off-peak card "
            "every other minute: POST /api/quote at 16:59 and 17:01 ET. "
            "cara holds the buyer role (keys from /api/orgs/initech/keys "
            "accept requests at POST /api/v1/requests); rudy is the router "
            "that reports usage. The admin signs contracts (POST "
            "/api/contracts); globex's mistral listing reproduces the "
            "architecture's worked example (0.072 billed = 0.06804 owed to "
            "the provider + 0.00396 take); GET /api/statement and "
            "/api/provider/statement show both sides of the same requests. "
            "globex's llama completion is free when the trailer reports "
            "finish_reason=content_filter; its mistral priority offer is "
            "private to umbrella (uma) and is not listed, quoted or named to "
            "initech; the admin reads quarantined codes at "
            "GET /api/unmapped (the seed leaves one: widget_tokens). pat and "
            "gil also hold reporter: their organization keys send the "
            "provider's own usage (POST /api/provider/reports); a report "
            "after the 24-hour deadline opens an issue the admin accepts or "
            "rejects at /api/issues; GET /api/usage is the final usage. "
            "globex also sells mistral in the batch mode (1.50/7.50 per M, "
            "half its realtime card): a buyer key submits POST /api/v1/batches "
            "and reads GET /api/v1/batches/{id}; items expire, billed nothing, "
            "24 hours after submission. The admin makes quota plans at POST "
            "/api/quota-plans and puts one in force for an organization, one "
            "of its keys, a listing or an offer at POST /api/quotas; GET "
            "/api/quotas shows each limit as read now. globex's mistral "
            "deployment declares 4 seats and its reserved offer sells them at "
            "0.50 per seat-hour: a buyer key reserves at POST "
            "/api/v1/reservations, then sends requests in mode reserved. "
            "The admin funds a platform promotion at POST /api/promotions "
            "(e.g. 20 % off globex's mistral listing for umbrella: umbrella "
            "pays 0.0576 of the 0.072, 0.0144 is promo_expense), gil funds "
            "globex's own at POST /api/provider/promotions (the same 0.0576, "
            "globex owed less), and a customer rider signed at POST "
            "/api/contracts may fund one too. An organization owner registers "
            "a webhook endpoint at POST /api/webhooks (the secret shown once) "
            "and receives batch.completed / batch.completed_partial / "
            "batch.failed when a job settles. acme's deepseek-r1 card prices "
            "the visible completion and the reasoning apart, and cached "
            "input (10,000 in, 800 content, 2,000 reasoning, 5,000 cached: "
            "0.012332); globex's deepseek-r1 in the priority tier prices "
            "reasoning at half the content price; acme's kokoro-82m prices "
            "characters per 1K rounded up and audio per minute billed per "
            "started second (report audio_out_duration with units "
            '{"audio_out_duration": "ms"}); globex\'s llama-3.1-405b prices '
            "the router's measured request_duration per second in started "
            "100 ms, at least 1 s; GET /api/metrics describes every metric "
            "and the units a price of it may be written in. The "
            "admin maps a quarantined code at POST /api/metrics/map (onto a "
            "catalog metric, or defined as its own) and reads what it did at "
            "GET /api/metrics/mappings. The portal: sign in at /login (any "
            "seeded account) and browse /portal/ — pia publishes (acme), rex "
            "reports and answers issues (globex), bea buys (initech)."
        ),
    ),
    Service(
        name="metering_api",
        app_path="services.metering_api.app:app",
        seed_path="services.metering_api.seed:run",
        description=(
            "Metered API billed to an organization: member usage rolls up, one "
            "shared quota binds every member, IETF RateLimit headers, exact "
            "Decimal pricing."
        ),
        port=8616,
        tags=("organizations", "metering", "quotas", "pricing", "rate-limit", "admin"),
        notes=(
            "acme has two members sharing one 10,000-token allowance: spend it "
            "as one and the other is refused."
        ),
    ),
    Service(
        name="multi_tenant",
        app_path="services.multi_tenant.app:app",
        seed_path="services.multi_tenant.seed:run",
        description=(
            "Project-management SaaS on the organizational user layer: "
            "organizations as tenants, per-organization roles, plans and seats, "
            "organization-owned API keys."
        ),
        port=8617,
        tags=("organizations", "multi-tenant", "rest", "admin", "auth"),
        notes=(
            "Log in first (POST /auth/login, then GET /api/me for the "
            "memberships the session holds); an X-Org-ID header may select "
            "another of your own memberships. Set "
            "MULTI_TENANT_MEMBERSHIP_MODE=multi for the "
            "multi-organization shape."
        ),
    ),
    Service(
        name="notes_api",
        app_path="services.notes_api.app:app",
        seed_path="services.notes_api.seed:run",
        description=(
            "Intermediate service: session auth, cursor pagination, "
            "a CounterCache-kept note count, FTS, HyperAdmin."
        ),
        port=8618,
        tags=("rest", "auth", "pagination", "fts", "admin"),
    ),
    Service(
        name="org_saas",
        app_path="services.org_saas.app:app",
        seed_path="services.org_saas.seed:run",
        description=(
            "Organizational users: memberships, per-org roles, invites, org API "
            "keys, plans and seats, usage rollup — one flag picks the shape."
        ),
        port=8625,
        tags=("organizations", "multi-tenant", "rbac", "metering", "plans", "admin"),
        notes=(
            "ORG_SAAS_MEMBERSHIP=multi (default) runs the open-signup, "
            "switchable shape; ORG_SAAS_MEMBERSHIP=single runs the "
            "invitation-only, one-organization-per-user shape. Set it for the "
            "seed and the server alike."
        ),
    ),
    Service(
        name="rest_api",
        app_path="services.rest_api.app:app",
        seed_path="services.rest_api.seed:run",
        description=(
            "Blog REST API: CRUD, session auth, API-key auth, CORS, OpenAPI docs."
        ),
        port=8619,
        tags=("rest", "openapi", "auth", "cors"),
    ),
    Service(
        name="semantic_search",
        app_path="services.semantic_search.app:app",
        seed_path="services.semantic_search.seed:run",
        description=(
            "pgvector nearest-neighbour search with HNSW cosine indexing over an "
            "OpenAI-compatible embeddings API."
        ),
        port=8620,
        tags=("pgvector", "embeddings", "search", "auth", "admin"),
        secrets=(
            SecretRequirement(
                env_var="EMBEDDINGS_API_KEY",
                min_length=1,
                purpose=(
                    "credential for the external embeddings service — no random "
                    "value can work, supply your own"
                ),
                generated=False,
            ),
        ),
        notes=(
            "Needs the pgvector extension; `hyper setup` creates it "
            "automatically. Point EMBEDDINGS_API_URL at a local Ollama/vLLM "
            "server to avoid a paid API. Accounts are platform users (admin with "
            "the staff role, demo); they and the pages work without the key."
        ),
    ),
    Service(
        name="task_queue",
        app_path="services.task_queue.app:app",
        seed_path="services.task_queue.seed:run",
        description=(
            "Background tasks: priorities, retry with backoff, dead letters, "
            "TaskGroup, cron; per-account submission, staff-only queue operations."
        ),
        port=8621,
        tags=("tasks", "queue", "cron", "admin", "auth", "rbac"),
        notes=(
            "Log in at POST /auth/login (alice submits tasks; admin, with "
            "HYPER_ADMIN_PASSWORD, operates the queue)."
        ),
    ),
    Service(
        name="websocket_chat",
        app_path="services.websocket_chat.app:app",
        seed_path="services.websocket_chat.seed:run",
        description=(
            "Real-time chat on the native Zig RFC 6455 server: rooms, presence, "
            "channel pub/sub, LiveQuery, platform sessions admitted before the "
            "upgrade."
        ),
        port=8622,
        tags=("websocket", "realtime", "presence", "auth", "admin"),
        notes=(
            "Accounts are platform users (admin with the staff role, alice). "
            "Every socket route refuses an anonymous upgrade with a 401."
        ),
    ),
    Service(
        name="pyjobby",
        app_path="services.pyjobby.app:app",
        seed_path="services.pyjobby.seed:run",
        description=(
            "PostgreSQL job platform with a durable execution engine: a worker "
            "fleet, cron scheduler and monitor beside a platform front serving "
            "its web admin behind sign-in and RBAC."
        ),
        port=8628,
        tags=("jobs", "durable-execution", "scheduler", "workers"),
        processes=(
            ServiceProcess(
                "worker",
                "hyper",
                (
                    "jobs",
                    "worker",
                    "-c",
                    "services/pyjobby/jobs.toml",
                    "--queue",
                    "default",
                ),
                "The worker fleet: claims and runs jobs on the default queue.",
            ),
            ServiceProcess(
                "scheduler",
                "hyper",
                ("jobs", "scheduler", "-c", "services/pyjobby/jobs.toml"),
                "Fires recurring (cron) schedules.",
            ),
            ServiceProcess(
                "monitor",
                "hyper",
                ("jobs", "monitor", "-c", "services/pyjobby/jobs.toml"),
                "Timeouts, dead-worker recovery and retention.",
            ),
        ),
        notes=(
            "The job engine (hyperdjango.jobs) as a service: its schema is "
            "its models (`hyper setup` builds it; the seed confirms it and "
            "seeds the roles jobs_viewer and jobs_operator with the accounts "
            "admin, operator and viewer). The web admin, its JSON API, "
            "/metrics and the live dashboard (/live, its WebSocket /ws) are "
            "the front's, behind sign-in. To watch a job finish, enqueue "
            "services.pyjobby.demo_jobs.EchoJob with DATABASE_URL set to the "
            "service's database (the manual commands below carry it): `uv run "
            "hyper jobs jobs enqueue services.pyjobby.demo_jobs.EchoJob "
            """--kwargs '{"message": "hi"}'` (services/pyjobby/README.md)."""
        ),
    ),
)


SERVICES: frozendict[str, Service] = frozendict({e.name: e for e in _REGISTRY})

#: Directories under ``services/`` that are NOT services, and why. Every other
#: directory there is a registered service: one a contributor adds without a
#: registry entry has no port, no database and no e2e wiring, and
#: nothing would say so. :func:`audit_registry` holds the tree to it, and flags
#: an exemption whose directory is gone or that the registry also lists.
NOT_SERVICES: frozendict[str, str] = frozendict({})


def service_names() -> tuple[str, ...]:
    """Every registered service name, in registry order."""
    return tuple(SERVICES)


def get_service(name: str) -> Service:
    """Look up one service, or fail naming every valid choice."""
    service = SERVICES.get(name)
    if service is None:
        raise UnknownServiceError(
            f"unknown service {name!r} — valid names: {', '.join(service_names())}"
        )
    return service


def app_path(name: str) -> str:
    """The ``module:attr`` import path for a service's ``HyperApp``."""
    return get_service(name).app_path


def seed_path(name: str) -> str | None:
    """The ``module:function`` seed path for a service, or ``None``."""
    return get_service(name).seed_path


def launch_order(name: str) -> tuple[Service, ...]:
    """The service plus its companions, dependencies first, de-duplicated.

    Companion graphs are shallow by construction, but a depth-first walk with a
    visiting set means a future cycle degrades to "each service once" instead of
    recursing forever.
    """
    ordered: list[Service] = []
    seen: set[str] = set()

    def visit(target: str) -> None:
        if target in seen:
            return
        seen.add(target)
        service = get_service(target)
        for companion in service.companions:
            visit(companion)
        ordered.append(service)

    visit(name)
    return tuple(ordered)


@dataclass(frozen=True, slots=True)
class PortConflict:
    """One pair of registry entries (or a registry entry and a reserved port)."""

    port: int
    holders: tuple[str, ...]


@dataclass(slots=True)
class RegistryAudit:
    """Result of :func:`audit_registry` — empty lists mean the registry is sound."""

    duplicate_ports: list[PortConflict] = field(default_factory=list)
    out_of_block_ports: list[PortConflict] = field(default_factory=list)
    missing_directories: list[str] = field(default_factory=list)
    unknown_companions: list[str] = field(default_factory=list)
    unexposed_paths: list[str] = field(default_factory=list)
    """Path bindings naming a file their companion does not expose."""
    duplicate_commands: list[str] = field(default_factory=list)
    """A prestart step and a declared process of one service sharing a name."""
    unregistered_directories: list[str] = field(default_factory=list)
    """Directories under services/ neither registered nor in NOT_SERVICES."""
    stale_exemptions: list[str] = field(default_factory=list)
    """NOT_SERVICES entries whose directory is gone, or that are registered."""

    @property
    def ok(self) -> bool:
        return not (
            self.duplicate_ports
            or self.out_of_block_ports
            or self.missing_directories
            or self.unknown_companions
            or self.unexposed_paths
            or self.duplicate_commands
            or self.unregistered_directories
            or self.stale_exemptions
        )


def _binding_problems(
    owner: str,
    companions: tuple[str, ...],
    tokens: tuple[CompanionToken, ...],
    urls: tuple[CompanionUrl, ...],
    paths: tuple[CompanionPath, ...],
) -> tuple[list[str], list[str]]:
    """The unknown companions and unexposed paths one set of bindings names.

    Every binding names a registered service that is one of the owner's
    companions -- a companion is what the runner starts before the owner, so
    a binding to anything else resolves against a process nobody started --
    and a path binding names a file that companion exposes.
    """
    unknown: list[str] = []
    unexposed: list[str] = []
    named = (
        *((b.companion, "token binding") for b in tokens),
        *((b.companion, "url binding") for b in urls),
        *((b.companion, "path binding") for b in paths),
    )
    for companion, kind in named:
        if companion not in SERVICES:
            unknown.append(f"{owner} -> {companion} ({kind})")
        elif companion not in companions:
            unknown.append(f"{owner} -> {companion} ({kind}, but not a companion)")
    for path_binding in paths:
        target = SERVICES.get(path_binding.companion)
        if target is None:
            continue
        if path_binding.exposed not in {e.name for e in target.exposes}:
            unexposed.append(
                f"{owner} -> {path_binding.companion}:{path_binding.exposed}"
            )
    return unknown, unexposed


def audit_registry() -> RegistryAudit:
    """Self-check the registry: unique in-block ports, real dirs, real companions,
    bindings that resolve, and every directory under ``services/`` registered or
    named in :data:`NOT_SERVICES`.

    Exposed as a function (not an import-time assertion) so a broken entry is
    reported by the test suite with full detail instead of exploding every
    ``hyper`` invocation at import.
    """
    audit = RegistryAudit()

    by_port: dict[int, list[str]] = {}
    for service in _REGISTRY:
        by_port.setdefault(service.port, []).append(service.name)

    for port, holders in sorted(by_port.items()):
        if len(holders) > 1:
            audit.duplicate_ports.append(PortConflict(port, tuple(holders)))
        if port not in SERVICE_PORT_BLOCK:
            audit.out_of_block_ports.append(PortConflict(port, tuple(holders)))

    for service in _REGISTRY:
        if not service.directory.is_dir():
            audit.missing_directories.append(service.name)
        for companion in service.companions:
            if companion not in SERVICES:
                audit.unknown_companions.append(f"{service.name} -> {companion}")
        for companion in service.soft_companions:
            if companion not in service.companions:
                audit.unknown_companions.append(
                    f"{service.name} -> {companion} (soft, but not a companion)"
                )
        owners = [
            (
                service.name,
                service.companion_tokens,
                service.companion_urls,
                service.companion_paths,
            ),
            *(
                (
                    f"{service.name}/{step.name}",
                    step.companion_tokens,
                    step.companion_urls,
                    step.companion_paths,
                )
                for step in service.prestart
            ),
        ]
        for owner, tokens, urls, paths in owners:
            unknown, unexposed = _binding_problems(
                owner, service.companions, tokens, urls, paths
            )
            audit.unknown_companions.extend(unknown)
            audit.unexposed_paths.extend(unexposed)
        # A prestart step and a declared process each get a unit named
        # hyperdjango-<service>-<name>.service: one name, one command.
        names = [
            *(step.name for step in service.prestart),
            *(spec.name for spec in service.processes),
        ]
        for name in sorted({n for n in names if names.count(n) > 1}):
            audit.duplicate_commands.append(f"{service.name}/{name}")

    # The other direction: every directory under services/ is a service or a
    # named exemption. Dot- and underscore-led entries (__pycache__) are not
    # source trees.
    for entry in sorted(SERVICES_ROOT.iterdir()):
        if not entry.is_dir() or entry.name.startswith((".", "_")):
            continue
        if entry.name not in SERVICES and entry.name not in NOT_SERVICES:
            audit.unregistered_directories.append(entry.name)
    for name in NOT_SERVICES:
        if name in SERVICES or not (SERVICES_ROOT / name).is_dir():
            audit.stale_exemptions.append(name)

    return audit
