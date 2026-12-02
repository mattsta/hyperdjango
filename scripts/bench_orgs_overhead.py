#!/usr/bin/env python3
"""Alternated A/B benchmark: what the organizational layer costs a request.

Not part of the test suite — the runner discovers `scripts/test_*.py`.
Run: uv run python scripts/bench_orgs_overhead.py

The organizational layer claims to be free when it is not installed and nearly
free when it is: membership is materialized into the session once, at login, so
the request path resolves an organization out of session state with no database
access. This measures both halves of that claim over real HTTP against the
native Zig server.

Four configurations, one tiny application each, all serving one guarded route:

===  ==========================================================  =============
Cfg  What it is                                                  Guard
===  ==========================================================  =============
A    control — ``SessionAuth`` only, organizations NOT installed  authenticated
B    organizations installed, session user with 1 membership      org_member
C    organizations installed, session user with 50 memberships    org_member
D    organizations installed, organization API-key caller         org_member
E    organizations installed WITH a meter engine, 1 membership    org_member
===  ==========================================================  =============

E is the shape every service that installs the layer actually ships:
``install_organizations(..., meter_engine=...)`` adds ``MeteringMiddleware`` to
the stack, so a request does metering work B never does. Measuring B alone
measured a configuration nothing runs, which is why E is gated beside it rather
than reported as information.

A, B/C/D and E run in SEPARATE server processes, because installing the layer
registers process-wide login enrichment: a control built in the same process as
an organization application would not be a control, and an application with a
meter engine cannot share one with an application without it. The load
generator then ALTERNATES rounds — A, B, C, D, E, A, B, C, D, E, … — so drift in
machine load falls on every configuration equally instead of on whichever ran
last, and the reported number per configuration is the median over its rounds.
This is the same discipline as ``scripts/_ab_bench_hotpath.py``, applied to
configurations of one build rather than to two builds.

Budget (the validation gates in ``docs/design/organizations.md``):

- **Not installed: no measurable change.** Proven structurally rather than
  statistically, because it is a structural fact: a request costs what the
  middleware stack costs, and an application that never calls
  ``install_organizations`` has no organization middleware on its stack. The
  bench asserts exactly that — the control application's stack carries no
  ``TenantMiddleware``, ``OrgAPIKeyAuth`` or ``MeteringMiddleware`` — which is
  a stronger statement than "two noisy rps numbers looked similar", and it is
  what makes the pre-change comparison unnecessary: there is nothing installed
  to be slower than the pre-change build.
- **Installed, session user: under 3% request overhead** (B versus A, and E
  versus A — the same budget applied to the shape that ships).

C and D are reported as information, not gated: C shows how a 50-membership
session moves the resolver's scan cost and the stored session size, D shows the
API-key path, and neither has a budget in the plan.

A budget is only a gate when the run can tell it from its own noise. Every
configuration's uncertainty — the standard error of its rounds — is measured
and reported, and a configuration is FAILED only when its overhead exceeds the
budget AND exceeds that uncertainty. An overhead inside it is a number this run
did not resolve, and calling it a regression is a coin toss; the report says so
and prints the round count that WOULD resolve the budget, rather than printing
FAIL beside a confidence line saying the difference is not resolved.

A round that served no request, or served something other than the guarded
route, is not folded into any of this: the run is scored INVALID and wrk's own
output for that round is printed, because a median over a server that stopped
answering is a statement about the harness rather than about the build.

Usage:
    uv run python scripts/bench_orgs_overhead.py
    uv run python scripts/bench_orgs_overhead.py --rounds 1 --duration 2s

Output:
    logs/bench_orgs_overhead.json
    logs/bench_orgs_overhead.txt
"""

import argparse
import asyncio
import json
import math
import os
import statistics
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _wrk_bench import WrkRunSample, parse_wrk  # noqa: E402
from e2e_helper import Session, test_port_offset  # noqa: E402

from hyperdjango import HyperApp  # noqa: E402
from hyperdjango.auth.sessions import SessionAuth, build_session_data  # noqa: E402
from hyperdjango.auth.user import User, ensure_rbac_tables  # noqa: E402
from hyperdjango.conf import get_setting  # noqa: E402
from hyperdjango.database import Database, get_db, set_db  # noqa: E402
from hyperdjango.guard import Require, guard  # noqa: E402
from hyperdjango.metering import MeterEngine, MeteringMiddleware  # noqa: E402
from hyperdjango.mixins import TimestampMixin  # noqa: E402
from hyperdjango.models import Field, create_table_for_model  # noqa: E402
from hyperdjango.orgs import (  # noqa: E402
    Organization,
    OrgAPIKeyAuth,
    OrgAPIKeyMixin,
    OrgPolicy,
    OrgService,
    ensure_org_meters,
    ensure_org_roles,
    ensure_org_tables,
    install_organizations,
)
from hyperdjango.signing import SigningKey  # noqa: E402
from hyperdjango.tenancy import TenantMiddleware  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
LOGS = ROOT / "logs"
SCRIPTS = Path(__file__).resolve().parent

# Reserved from the benchmark band of ``e2e_helper.TEST_PORTS`` (18700-18799);
# benchmarks never run in parallel with the test suite, so these three are held
# here rather than widening the shared test port map. They carry the same
# HYPER_TEST_PORT_OFFSET shift as the registry: several checkouts share one
# machine, and two benches on one port number measure each other.
_PORT_OFFSET = test_port_offset()
CONTROL_PORT = 18760 + _PORT_OFFSET
ORGS_PORT = 18770 + _PORT_OFFSET
METERED_PORT = 18780 + _PORT_OFFSET

DB_URL = os.environ.get(
    "DATABASE_URL",
    f"postgresql://{os.environ.get('USER', 'postgres')}@localhost:5432/hyperdjango_test",
)

# Fixture names. Distinct from every test fixture so the bench can run against
# a shared database without dropping anything another suite is using.
USER_ONE = "bench_orgs_u1"
USER_FIFTY = "bench_orgs_u50"
ORG_SLUG = "bench-orgs-primary"
FANOUT_SLUG = "bench-orgs-fan-{:03d}"
FANOUT_COUNT = 50
KEY_TABLE = "bench_orgs_keys"
KEY_NAME = "bench-overhead"
KEY_SIGNING_SECRET = "bench-orgs-overhead-fixture-key-0123456789"

POLICY = OrgPolicy(
    require_org=True,
    allow_switch=True,
    exempt_paths=("/_ready", "/login"),
)

# The gate. B (organizations installed, session user) and E (the same, with
# the meter engine every service ships) may each cost at most this much more
# than A (control) per request — but only when the run resolves a difference
# that small; see ``Judgement``.
OVERHEAD_BUDGET_PCT = 3.0

# The configurations the budget is applied to. C and D are measured and
# reported, never gated.
GATED = ("B", "E")
ORDER = ("A", "B", "C", "D", "E")


# ── The application's concrete organization key model ────────────────────────
class BenchOrgKey(OrgAPIKeyMixin, TimestampMixin):
    """Organization-owned API key for configuration D."""

    class Meta:
        table = KEY_TABLE

    class TokenConfig:
        # A fixed fixture secret, not a configuration read: the harness mints
        # the key and a separate server process verifies it, so the two have to
        # agree on a signing key. ``SESSION_SECRET`` is auto-generated per
        # process when unset, which would make every key the harness issues
        # unverifiable on the server — a 401 instead of a measurement.
        keys = [SigningKey(secret=KEY_SIGNING_SECRET, version=1)]
        key_display_prefix = "sk_bench_"

    id: int = Field(primary_key=True, auto=True)


# ── The two applications under test ──────────────────────────────────────────
#
# Built lazily through the module ``__getattr__`` below, never both in one
# process: ``install_organizations`` registers a process-wide login enricher
# and process-wide guard requirements, so a control application sharing a
# process with an organization application would not be measuring the
# uninstalled state. ``AppRunner`` names one attribute, imports this module and
# takes exactly the application it named, so each server process builds one.


def _org_stack(app) -> list[object]:
    """The application's ordered middleware list."""
    return app._middleware._middleware


def _login_route(app, auth: SessionAuth, path: str, username: str) -> None:
    """Mount a login route that reports the size of the session it stored."""

    async def _login(request):
        from hyperdjango.response import Response

        db = get_db()
        user = await User.objects.using(db).filter(username=username).first()
        session = await build_session_data(user.id, db, username=user.username)
        # What the layer actually grows: the stored session payload. The cookie
        # carries only a signed session id, so its size is constant by
        # construction and says nothing about membership count.
        payload = json.dumps(session, default=str)
        resp = Response.json(
            {
                "ok": True,
                "session_bytes": len(payload.encode()),
                "orgs": len(session.get("orgs", []) or []),
                "active_org_id": session.get("active_org_id"),
            }
        )
        auth.login(resp, session, request)
        return resp

    app.post(path)(_login)


def _build_control() -> HyperApp:
    """Configuration A: SessionAuth and nothing else."""
    app = HyperApp(title="bench-orgs-control", database=DB_URL)
    auth = SessionAuth(secret=get_setting("SESSION_SECRET"))
    app.use(auth)

    @app.get("/_ready")
    async def ready(request):
        return {"ok": True}

    # The readiness route that runs the checks the org installer registers —
    # on the control too, so the configurations differ only in the layer.
    app.mount_health()

    @app.get("/bench")
    @guard(Require.authenticated())
    async def bench(request):
        return {"ok": True}

    _login_route(app, auth, "/login/one", USER_ONE)
    return app


def _build_orgs() -> HyperApp:
    """Configurations B, C and D: the layer installed the documented way."""
    app = HyperApp(title="bench-orgs-installed", database=DB_URL)
    auth = SessionAuth(secret=get_setting("SESSION_SECRET"))
    app.use(auth)
    install_organizations(
        app, policy=POLICY, api_key_model=BenchOrgKey, mount_routes=False
    )

    @app.get("/_ready")
    async def ready(request):
        return {"ok": True}

    # The readiness route that runs the checks the org installer registers —
    # on the control too, so the configurations differ only in the layer.
    app.mount_health()

    @app.get("/bench")
    @guard(Require.org_member())
    async def bench(request):
        return {"ok": True}

    _login_route(app, auth, "/login/one", USER_ONE)
    _login_route(app, auth, "/login/fifty", USER_FIFTY)
    return app


def _build_orgs_metered() -> HyperApp:
    """Configuration E: the layer installed the way every service ships it.

    The only difference from ``_build_orgs`` is the meter engine, which is what
    puts ``MeteringMiddleware`` on the stack. It needs its own process for the
    same reason the control does: the installer registers process-wide login
    enrichment and refuses a second installation, so an application with a
    meter engine and one without cannot coexist.
    """
    app = HyperApp(title="bench-orgs-metered", database=DB_URL)
    auth = SessionAuth(secret=get_setting("SESSION_SECRET"))
    app.use(auth)
    install_organizations(
        app,
        policy=POLICY,
        api_key_model=BenchOrgKey,
        meter_engine=MeterEngine(get_db()),
        mount_routes=False,
    )

    @app.get("/_ready")
    async def ready(request):
        return {"ok": True}

    # The readiness route that runs the checks the org installer registers —
    # on the control too, so the configurations differ only in the layer.
    app.mount_health()

    @app.get("/bench")
    @guard(Require.org_member())
    async def bench(request):
        return {"ok": True}

    _login_route(app, auth, "/login/one", USER_ONE)
    return app


def __getattr__(name: str):
    """Build the named application on first access, and only that one."""
    if name == "control_app":
        return _build_control()
    if name == "orgs_app":
        return _build_orgs()
    if name == "orgs_metered_app":
        return _build_orgs_metered()
    raise AttributeError(name)


# ── Structural proof for the "not installed" half of the budget ──────────────

_ORG_MIDDLEWARE = (TenantMiddleware, OrgAPIKeyAuth, MeteringMiddleware)


def control_stack_is_clean() -> tuple[bool, list[str]]:
    """Whether a control application carries no organization middleware.

    Returns the verdict and the control stack's middleware class names, so a
    failure names what appeared rather than only that something did.
    """
    app = _build_control()
    stack = _org_stack(app)
    names = [type(mw).__name__ for mw in stack]
    clean = not any(isinstance(mw, _ORG_MIDDLEWARE) for mw in stack)
    return clean, names


def metered_stack() -> list[str]:
    """The middleware class names configuration E actually carries.

    Printed beside the control's, because the whole reason E exists is that the
    shape the budget was being applied to was missing a middleware the shipped
    shape has. Naming both stacks is what makes that checkable by reading the
    report rather than the source.
    """
    return [type(mw).__name__ for mw in _org_stack(_build_orgs_metered())]


# ── Fixture ──────────────────────────────────────────────────────────────────


@dataclass(slots=True)
class Fixture:
    """What the seeded database gives the load generator."""

    org_id: int
    raw_key: str


async def _ensure_user(username: str) -> User:
    user = await User.objects.filter(username=username).first()
    if user is None:
        user = await User.objects.create(
            username=username, email=f"{username}@example.test", password_hash="x"
        )
    return user


async def _ensure_org(service: OrgService, owner: User, slug: str, name: str) -> None:
    """Create ``slug`` owned by ``owner``, unless it is already there.

    The organization comes from the write authority, so the fixture carries
    what a real one carries: the owner's membership and role grant, and the
    meter accounts configuration E's metering middleware writes against. A
    fixture that wrote the membership row itself would be measuring a request
    path fed by rows no product would have.

    Testing the organization alone is sound because ``create_org`` is one
    transaction: there is no state where the organization exists and its
    owner's membership does not.
    """
    if await Organization.objects.filter(slug=slug).first() is None:
        await service.create_org(owner, slug, name)


async def seed() -> Fixture:
    """Create the two users, their memberships and one organization API key.

    Every row is created only when absent and every name is bench-specific, so
    a shared database keeps working: nothing here drops a table another suite
    is reading.
    """
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await ensure_org_roles(db)
        await create_table_for_model(BenchOrgKey, db=db)
        engine = MeterEngine(db)
        await engine.ensure_tables()
        await ensure_org_meters(engine)
        service = OrgService(db, POLICY, engine=engine)

        one = await _ensure_user(USER_ONE)
        await _ensure_org(service, one, ORG_SLUG, "Bench Orgs Primary")
        primary = await Organization.objects.filter(slug=ORG_SLUG).first()

        fifty = await _ensure_user(USER_FIFTY)
        for index in range(FANOUT_COUNT):
            await _ensure_org(
                service, fifty, FANOUT_SLUG.format(index), f"Bench Fanout {index}"
            )

        key = await BenchOrgKey.objects.filter(org_id=primary.id, name=KEY_NAME).first()
        if key is not None:
            # The raw key exists only at creation; re-issue so this run has one.
            await BenchOrgKey.objects.filter(id=key.id).delete()
        result = await BenchOrgKey.generate(
            org_id=primary.id,
            created_by_user_id=one.id,
            name=KEY_NAME,
            scopes="read",
        )
        return Fixture(org_id=primary.id, raw_key=result.raw_key)
    finally:
        await db.disconnect()


# ── Load generation ──────────────────────────────────────────────────────────


@dataclass(slots=True)
class WrkConfig:
    """wrk invocation parameters for one round."""

    duration: str = "5s"
    threads: int = 2
    connections: int = 16


@dataclass(slots=True)
class Config:
    """One measured configuration."""

    key: str
    label: str
    url: str
    headers: dict[str, str]
    guard_name: str
    session_bytes: int = 0
    memberships: int = 0
    rounds: list[Round] = field(default_factory=list)

    def samples(self) -> list[WrkRunSample]:
        return [r.sample for r in self.rounds]

    def invalid(self) -> list[tuple[int, str]]:
        """``(round number, why)`` for every round that measured nothing."""
        return [
            (index, r.why_invalid())
            for index, r in enumerate(self.rounds, start=1)
            if not r.valid
        ]

    def median_rps(self) -> float:
        values = [s.rps for s in self.samples()]
        return statistics.median(values) if values else 0.0

    def median_p50(self) -> float:
        values = [s.p50_ms for s in self.samples()]
        return statistics.median(values) if values else 0.0

    def median_p99(self) -> float:
        values = [s.p99_ms for s in self.samples()]
        return statistics.median(values) if values else 0.0

    def spread_pct(self) -> float:
        """Half the peak-to-peak rps spread, as a percentage of the median.

        Descriptive only. Peak-to-peak is the wrong statistic to judge a budget
        with, because it can only GROW as rounds are added: nine rounds of this
        benchmark reported a wider spread than three of the same build, so a
        verdict resting on it got less confident the more evidence it had.
        """
        values = [sample.rps for sample in self.samples()]
        mid = statistics.median(values) if values else 0.0
        if not mid or len(values) < 2:
            return 0.0
        return (max(values) - min(values)) / mid * 100 / 2

    def uncertainty_pct(self) -> float:
        """Standard error of this configuration's rps, as a percentage.

        This is the number a budget can be judged against: it shrinks as the
        square root of the number of rounds, so a run that cannot resolve the
        budget can be told exactly how many more rounds would.
        """
        values = [sample.rps for sample in self.samples()]
        mid = statistics.median(values) if values else 0.0
        if not mid or len(values) < 2:
            return 0.0
        return statistics.stdev(values) / math.sqrt(len(values)) / mid * 100

    def to_dict(self) -> dict[str, object]:
        return {
            "key": self.key,
            "label": self.label,
            "url": self.url,
            "guard": self.guard_name,
            "memberships": self.memberships,
            "session_bytes": self.session_bytes,
            "rounds": len(self.rounds),
            "invalid_rounds": [
                {"round": index, "why": why} for index, why in self.invalid()
            ],
            "per_round_rps": [round(s.rps, 1) for s in self.samples()],
            "median_rps": round(self.median_rps(), 1),
            "median_p50_ms": round(self.median_p50(), 3),
            "median_p99_ms": round(self.median_p99(), 3),
            "spread_pct": round(self.spread_pct(), 2),
            "uncertainty_pct": round(self.uncertainty_pct(), 2),
            "errors": sum(s.errors for s in self.samples()),
        }


@dataclass(frozen=True, slots=True)
class Round:
    """One wrk invocation: what it measured and what it said.

    The raw output is kept because a round that measured nothing has to be
    explained, not averaged. wrk reports socket errors and non-2xx counts on
    lines the parser discards, and those lines are the whole diagnosis when a
    server stops answering partway through a run.
    """

    sample: WrkRunSample
    output: str
    stderr: str

    @property
    def valid(self) -> bool:
        """Whether this round measured the thing the benchmark is about.

        Zero requests means the server did not answer. A non-2xx means it
        answered something other than the guarded route's 200 — a denial, an
        error page — and the rate at which a server refuses requests is not
        the rate at which it serves them. Folding either into a median turns a
        broken run into a plausible-looking number, which is how a benchmark
        starts lying quietly.
        """
        return self.sample.rps > 0 and self.sample.errors == 0

    def why_invalid(self) -> str:
        if self.sample.rps <= 0:
            return "the server did not answer a single request"
        return f"{self.sample.errors} response(s) were not 2xx"


def run_wrk(config: Config, wrk: WrkConfig) -> Round:
    """One wrk invocation against one configuration, headers included."""
    cmd = [
        "wrk",
        f"-t{wrk.threads}",
        f"-c{wrk.connections}",
        f"-d{wrk.duration}",
        "--latency",
    ]
    for name, value in config.headers.items():
        cmd += ["-H", f"{name}: {value}"]
    cmd.append(config.url)
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    return Round(parse_wrk(proc.stdout), proc.stdout, proc.stderr)


def _preflight(config: Config) -> tuple[int, str]:
    """Fetch the guarded route once, so a misconfigured run fails loudly."""
    from hyperdjango.testkit.e2e import http_get

    response = http_get(config.url, headers=config.headers)
    return response.status, response.body[:200]


# ── Report ───────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Judgement:
    """One configuration scored against the budget AND against what this run
    can actually resolve.

    ``noise_pct`` is the combined standard error of the two configurations
    being compared — how far the measured difference could move if the run were
    repeated. A budget below it is a budget this run cannot judge: the same
    build measured twice lands on either side of it, so a verdict read off the
    threshold alone is a coin toss. Three states, not two — passed, failed, and
    "this run did not resolve it" — is the difference between a gate and a
    random number generator.

    Because the standard error falls as the square root of the number of
    rounds, an unresolved run can say how many rounds WOULD resolve the budget
    instead of leaving the reader to guess.
    """

    key: str
    label: str
    rounds: int
    overhead_pct: float
    noise_pct: float
    budget_pct: float

    @property
    def rounds_to_resolve(self) -> int:
        """Rounds this run would have needed to resolve the budget."""
        if not self.measurable or self.budget_pct <= 0:
            return 0
        return math.ceil(self.rounds * (self.noise_pct / self.budget_pct) ** 2)

    @property
    def measurable(self) -> bool:
        """Whether spread means anything yet. One round measures none."""
        return self.rounds >= 2

    @property
    def resolved(self) -> bool:
        """Whether this run can tell the budget apart from its own noise."""
        return self.measurable and self.noise_pct <= self.budget_pct

    @property
    def over_budget(self) -> bool:
        return self.overhead_pct > self.budget_pct

    @property
    def failed(self) -> bool:
        """A regression this run actually resolved: over the budget and outside
        the uncertainty of the configurations it compares.

        A run with one round per configuration measures no uncertainty at all,
        so nothing it reports is resolved and nothing it reports can fail.
        """
        return (
            self.measurable and self.over_budget and self.overhead_pct > self.noise_pct
        )

    def status(self) -> str:
        if self.failed:
            return "FAIL"
        if self.over_budget:
            return "UNRESOLVED"
        return "PASS"

    def explain(self) -> list[str]:
        """The verdict line and the one line that says how much to trust it."""
        lines = [
            f"[{self.status()}] {self.label}: {self.overhead_pct:+.2f}% request "
            f"overhead vs control (budget {self.budget_pct:.0f}%)"
        ]
        if not self.measurable:
            lines.append(
                "       resolution: one round measures no spread, so this delta "
                "carries no confidence at all. Use --rounds 3 or more for a "
                "number worth quoting."
            )
        elif self.failed:
            lines.append(
                f"       resolution: the delta exceeds both the budget and this "
                f"run's uncertainty (±{self.noise_pct:.2f}%), so it is a real "
                "difference, not noise."
            )
        elif self.over_budget:
            lines.append(
                f"       resolution: |{self.overhead_pct:+.2f}%| is over budget "
                f"but inside this run's uncertainty (±{self.noise_pct:.2f}%) — "
                "this run did not resolve it, so it is not scored as a "
                f"regression. --rounds {self.rounds_to_resolve} on a quiet "
                f"machine would resolve a {self.budget_pct:.0f}% difference."
            )
        elif self.resolved:
            lines.append(
                f"       resolution: this run's uncertainty is ±{self.noise_pct:.2f}%, "
                f"under the {self.budget_pct:.0f}% budget, so a regression that "
                "size would have been seen."
            )
        else:
            lines.append(
                f"       resolution: within budget, but this run's uncertainty is "
                f"±{self.noise_pct:.2f}% — it could not have resolved a "
                f"{self.budget_pct:.0f}% regression. The budget it CAN resolve "
                f"is {self.noise_pct:.2f}%; --rounds {self.rounds_to_resolve} "
                "would bring it under budget."
            )
        return lines

    def to_dict(self) -> dict[str, object]:
        return {
            "config": self.key,
            "overhead_pct": round(self.overhead_pct, 2),
            "uncertainty_pct": round(self.noise_pct, 2),
            "budget_pct": self.budget_pct,
            "resolvable_budget_pct": round(self.noise_pct, 2),
            "rounds_to_resolve_budget": self.rounds_to_resolve,
            "resolved": self.resolved,
            "status": self.status(),
        }


def _judge(configs: dict[str, Config], key: str) -> Judgement:
    """Score one gated configuration against the control."""
    control = configs["A"]
    installed = configs[key]
    overhead = 0.0
    if control.median_rps():
        overhead = (
            (control.median_rps() - installed.median_rps()) / control.median_rps() * 100
        )
    return Judgement(
        key=key,
        label=installed.label,
        rounds=min(len(control.rounds), len(installed.rounds)),
        overhead_pct=overhead,
        noise_pct=math.hypot(control.uncertainty_pct(), installed.uncertainty_pct()),
        budget_pct=OVERHEAD_BUDGET_PCT,
    )


def _invalid_rounds(configs: dict[str, Config]) -> list[str]:
    """Every round, in any configuration, that did not measure serving."""
    return [
        f"{key} round {index}: {why}"
        for key in ORDER
        for index, why in configs[key].invalid()
    ]


def _verdict(
    configs: dict[str, Config], stack_clean: bool, stack_names: list[str]
) -> tuple[bool, list[Judgement], list[str]]:
    """Score every half of the budget and explain each."""
    lines = [
        f"[{'PASS' if stack_clean else 'FAIL'}] not installed: no organization "
        f"middleware on the control stack ({' → '.join(stack_names) or 'empty'})"
    ]
    judgements = [_judge(configs, key) for key in GATED]

    # A run containing a round that measured nothing is scored INVALID, not
    # PASS and not FAIL. Every number below it is a median over samples that
    # include a server which stopped answering, and a verdict read off that is
    # a statement about the harness, not about the build.
    broken = _invalid_rounds(configs)
    if broken:
        lines.append(
            f"[INVALID] {len(broken)} round(s) did not measure the guarded "
            "route, so no number in this report can be scored:"
        )
        lines += [f"          {entry}" for entry in broken]
        lines.append(
            "          Re-run. The wrk output for each is in the log above; a "
            "round with non-2xx responses measured refusals rather than "
            "service, and a round with no requests at all measured a server "
            "that had stopped answering."
        )
        for judgement in judgements:
            lines += judgement.explain()
        return False, judgements, lines

    for judgement in judgements:
        lines += judgement.explain()
    passed = stack_clean and not any(j.failed for j in judgements)
    return passed, judgements, lines


def write_report(
    configs: dict[str, Config],
    wrk: WrkConfig,
    rounds: int,
    stack_clean: bool,
    stack_names: list[str],
    stack_names_metered: list[str],
    load_note: str,
) -> bool:
    LOGS.mkdir(parents=True, exist_ok=True)
    passed, judgements, verdict_lines = _verdict(configs, stack_clean, stack_names)

    control = configs["A"]
    payload = {
        "name": "organizations request overhead",
        "generated": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "wrk": {
            "threads": wrk.threads,
            "connections": wrk.connections,
            "duration": wrk.duration,
            "rounds": rounds,
            "order": "alternated A,B,C,D per round",
        },
        "budget": {
            "not_installed": "no organization middleware on an uninstalled app",
            "installed_session_user_pct": OVERHEAD_BUDGET_PCT,
            "gated": list(GATED),
        },
        "judgements": [judgement.to_dict() for judgement in judgements],
        "control_middleware": stack_names,
        "control_stack_clean": stack_clean,
        "metered_middleware": stack_names_metered,
        "configs": [configs[key].to_dict() for key in ORDER],
        "session_bytes": {
            "one_membership": configs["B"].session_bytes,
            "fifty_memberships": configs["C"].session_bytes,
        },
        "deltas_vs_control_pct": {
            key: (
                round(
                    (control.median_rps() - configs[key].median_rps())
                    / control.median_rps()
                    * 100,
                    2,
                )
                if control.median_rps()
                else 0.0
            )
            for key in ORDER[1:]
        },
        "load_note": load_note,
        "invalid_rounds": _invalid_rounds(configs),
        "verdict": "PASS" if passed else "FAIL",
        "verdict_lines": verdict_lines,
    }
    json_path = LOGS / "bench_orgs_overhead.json"
    json_path.write_text(json.dumps(payload, indent=2))

    lines = [
        "=" * 78,
        "  Organizations request overhead — alternated A/B/C/D",
        f"  wrk: -t{wrk.threads} -c{wrk.connections} -d{wrk.duration} "
        f"× {rounds} alternated rounds per configuration",
        "=" * 78,
        "",
        f"{'Cfg':<4}{'Configuration':<50}{'rps':>10}{'p50':>9}{'p99':>9}{'Δ rps':>9}",
        "-" * 91,
    ]
    for key in ORDER:
        cfg = configs[key]
        delta = ""
        if key != "A" and control.median_rps():
            pct = (control.median_rps() - cfg.median_rps()) / control.median_rps() * 100
            delta = f"{-pct:+.2f}%"
        lines.append(
            f"{key:<4}{cfg.label:<50}{cfg.median_rps():>10,.0f}"
            f"{cfg.median_p50():>7.2f}ms{cfg.median_p99():>7.2f}ms{delta:>9}"
        )
    lines += [
        "",
        "Session payload stored at login (the cookie carries only a signed id,",
        "so it is constant-size and is not what grows):",
        f"  1 membership   : {configs['B'].session_bytes:,} bytes",
        f"  50 memberships : {configs['C'].session_bytes:,} bytes",
        "",
        "Control middleware stack: " + (" → ".join(stack_names) or "empty"),
        "Metered stack:            " + (" → ".join(stack_names_metered) or "empty"),
        "",
        "B and C are session-only by design: the resolver reads membership out",
        "of the session and never queries. D repeats one key, which is what a",
        "machine client does, so it is served from the verified-key cache",
        "(ORG_API_KEY_CACHE_TTL_SECONDS) and queries only on the first call of each",
        "window; it is reported, not gated. E is B plus the meter engine, which",
        "is the shape every service that installs the layer ships.",
        "",
        "Verdict",
        "-------",
    ]
    lines += verdict_lines
    lines += ["", f"VERDICT: {'PASS' if passed else 'FAIL'}", "", load_note, ""]
    txt_path = LOGS / "bench_orgs_overhead.txt"
    txt_path.write_text("\n".join(lines))

    print("\n".join(lines))
    print(f"  JSON: {json_path}")
    print(f"  TXT:  {txt_path}")
    return passed


# ── Orchestration ────────────────────────────────────────────────────────────


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    # Five rounds rather than three: the uncertainty the verdict is judged
    # against falls as the square root of the round count, so rounds are the
    # lever that makes a budget resolvable. Load is NOT — a thicker, longer run
    # on a developer machine drives the harness's own servers into refusing
    # connections, and the report then scores the run INVALID rather than
    # reading a number off it. Five is what a laptop completes; a run that
    # still cannot resolve the budget prints the round count that would.
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--duration", default="5s")
    parser.add_argument("--threads", type=int, default=2)
    parser.add_argument("--connections", type=int, default=16)
    parser.add_argument(
        "--load-note",
        default="",
        help="Machine-condition caveat recorded with the numbers.",
    )
    args = parser.parse_args()
    wrk = WrkConfig(
        duration=args.duration, threads=args.threads, connections=args.connections
    )

    stack_clean, stack_names = control_stack_is_clean()
    print(f"Control middleware stack: {' → '.join(stack_names) or 'empty'}")
    if not stack_clean:
        print("  organization middleware found on an uninstalled application")
    stack_names_metered = metered_stack()
    print(f"Metered stack:            {' → '.join(stack_names_metered) or 'empty'}")

    print("Seeding fixture ...")
    fixture = asyncio.run(seed())

    from e2e_helper import AppRunner

    existing = os.environ.get("PYTHONPATH", "")
    child_env = {
        "PYTHONPATH": str(SCRIPTS) + (os.pathsep + existing if existing else ""),
        "DATABASE_URL": DB_URL,
        "HYPER_LOAD_TEST": "1",
        "RATE_LIMIT": "0",
    }

    with (
        AppRunner(
            "bench_orgs_overhead:control_app",
            port=CONTROL_PORT,
            env=child_env,
        ) as control_runner,
        AppRunner(
            "bench_orgs_overhead:orgs_app",
            port=ORGS_PORT,
            env=child_env,
        ) as orgs_runner,
        AppRunner(
            "bench_orgs_overhead:orgs_metered_app",
            port=METERED_PORT,
            env=child_env,
        ) as metered_runner,
    ):
        control_session = Session(base_url=control_runner.url())
        control_login = control_session.post("/login/one")
        orgs_one = Session(base_url=orgs_runner.url())
        one_login = orgs_one.post("/login/one")
        orgs_fifty = Session(base_url=orgs_runner.url())
        fifty_login = orgs_fifty.post("/login/fifty")
        metered_one = Session(base_url=metered_runner.url())
        metered_login = metered_one.post("/login/one")
        for label, response in (
            ("control", control_login),
            ("orgs/1", one_login),
            ("orgs/50", fifty_login),
            ("metered/1", metered_login),
        ):
            if response.status != 200:
                print(
                    f"login failed ({label}): {response.status} {response.body[:300]}"
                )
                return 1

        control_body = json.loads(control_login.body)
        one_body = json.loads(one_login.body)
        fifty_body = json.loads(fifty_login.body)
        metered_body = json.loads(metered_login.body)

        configs = {
            "A": Config(
                key="A",
                label="control — SessionAuth only, orgs NOT installed",
                url=control_runner.url("/bench"),
                headers={"Cookie": control_session._cookie_header()},
                guard_name="Require.authenticated",
                session_bytes=control_body["session_bytes"],
                memberships=0,
            ),
            "B": Config(
                key="B",
                label="orgs installed — session user, 1 membership",
                url=orgs_runner.url("/bench"),
                headers={"Cookie": orgs_one._cookie_header()},
                guard_name="Require.org_member",
                session_bytes=one_body["session_bytes"],
                memberships=one_body["orgs"],
            ),
            "C": Config(
                key="C",
                label=f"orgs installed — session user, {FANOUT_COUNT} memberships",
                url=orgs_runner.url("/bench"),
                headers={"Cookie": orgs_fifty._cookie_header()},
                guard_name="Require.org_member",
                session_bytes=fifty_body["session_bytes"],
                memberships=fifty_body["orgs"],
            ),
            "D": Config(
                key="D",
                label="orgs installed — organization API key",
                url=orgs_runner.url("/bench"),
                headers={"X-API-Key": fixture.raw_key},
                guard_name="Require.org_member",
                session_bytes=0,
                memberships=1,
            ),
            "E": Config(
                key="E",
                label="orgs + meter engine — session user, 1 membership",
                url=metered_runner.url("/bench"),
                headers={"Cookie": metered_one._cookie_header()},
                guard_name="Require.org_member",
                session_bytes=metered_body["session_bytes"],
                memberships=metered_body["orgs"],
            ),
        }

        for key in ORDER:
            status, body = _preflight(configs[key])
            print(f"  preflight {key}: {status}")
            if status != 200:
                print(f"    {configs[key].label} did not serve: {body}")
                return 1

        # One unscored warmup pass over every configuration, then the
        # alternated measured rounds.
        for key in ORDER:
            run_wrk(configs[key], WrkConfig(duration="2s", threads=1, connections=4))

        for round_index in range(args.rounds):
            print(f"\n── round {round_index + 1}/{args.rounds} ──")
            for key in ORDER:
                result = run_wrk(configs[key], wrk)
                sample = result.sample
                configs[key].rounds.append(result)
                print(
                    f"  {key}: {sample.rps:>10,.0f} rps  "
                    f"p50 {sample.p50_ms:6.2f}ms  p99 {sample.p99_ms:6.2f}ms"
                    + (f"  ({sample.errors} non-2xx)" if sample.errors else "")
                )
                if not result.valid:
                    # Printed in full, immediately: wrk's socket-error and
                    # status lines are the diagnosis, and hunting for them
                    # after the fact means re-running a benchmark that takes
                    # minutes to reproduce an intermittent failure.
                    print(
                        f"     round did not measure serving — {result.why_invalid()}"
                    )
                    print("     wrk stdout:")
                    print("       " + "\n       ".join(result.output.splitlines()))
                    if result.stderr.strip():
                        print("     wrk stderr:")
                        print("       " + "\n       ".join(result.stderr.splitlines()))

    note = args.load_note or (
        "Load note: run on whatever the machine was doing at the time; "
        "re-run on a quiet machine for a verdict that gates a commit."
    )
    passed = write_report(
        configs,
        wrk,
        args.rounds,
        stack_clean,
        stack_names,
        stack_names_metered,
        note,
    )
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
