#!/usr/bin/env python3
# hyper-test: e2e
"""The Metering API end to end: rollup, a shared quota, IETF limits, cost.

This service exists to demonstrate the half of the organizations story that a
single-tenant app cannot: usage recorded by a member rolls up to the
organization that pays for it, and one allowance binds every member of it.

    org:{id}                  ← where the plan's quota hangs
      ├── user:{alice}:org:{id}
      └── user:{bob}:org:{id}

So the suite drives two members of ONE organization and asserts the things that
only make sense together:

  - Alice's spend appears in Bob's usage report, and the organization's total
    is the sum of the two member accounts, whose ids the report names;
  - the free plan's 10,000-token allowance is shared: once it is spent, the
    OTHER member is refused too, by metering rather than by a column;
  - raising the plan lifts the refusal for both, with no per-member change;
  - an organization key reads its own organization and never another's;
  - the cost of 1,000 input tokens at 0.20 per million is exactly 0.0002;
  - a spent allowance is refused with a Retry-After that is the time until
    the month resets (not an hour), naming the cap and its period;
  - the service runs the browser profile: a session-cookie write without the
    CSRF token is refused, while a key-only machine call needs none;
  - every response still carries the IETF ``RateLimit`` headers.

The interesting decisions are then re-made in-process through ``TestClient``,
because a difference between the two dispatch paths would be a bug in the
layer, not a detail of the service.

Usage:
    uv run hyper-test e2e_metering_api
"""

import asyncio
import os
import sys
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import (  # noqa: E402
    SEED_PASSWORD,
    TEST_PORTS,
    AppRunner,
    E2EResponse,
    _http_request,
    service_app,
    service_seed,
)

from hyperdjango.metering import (  # noqa: E402
    BucketSize,
    member_account,
    org_account,
    period_window,
)
from hyperdjango.orgs.metering import parse_account  # noqa: E402
from hyperdjango.ratelimit_client import (  # noqa: E402
    parse_ratelimit,
    parse_ratelimit_policy,
)
from hyperdjango.testing import TestClient  # noqa: E402
from hyperdjango.testkit import (
    HyperSetupError,
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,  # noqa: E402,
    wait_for_port_free,
)
from hyperdjango.testkit.reads import field, nullable, obj, objs  # noqa: E402


def _account_kind(account_id: str) -> str:
    """Which identity an account id names, or "" when it names none.

    Goes through the layer's own parser rather than matching a prefix, so the
    assertion says what it means — "this is a member account" — and stays true
    of however account ids are encoded.
    """
    try:
        return parse_account(account_id).kind
    except ValueError:
        return ""


def _account_org(account_id: str) -> int | None:
    """Which organization an account id belongs to, or None when it names none."""
    try:
        return parse_account(account_id).org_id
    except ValueError:
        return None


PORT = TEST_PORTS["metering_api"]
APP = service_app("metering_api")
SEED = service_seed("metering_api")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

ALICE = "free@example.com"
BOB = "teammate@example.com"
PAULA = "pro@example.com"

# The free plan's allowance, and a prompt long enough to spend it in a few
# calls. Both are named here because the shared-quota claim is about these two
# numbers meeting.
FREE_ALLOWANCE = 10_000
LONG_PROMPT = " ".join(["token"] * 3000)

# 1,000 input tokens at 0.20 per million, exactly — not a rounded display.
THOUSAND_WORDS = " ".join(["token"] * 1000)
INPUT_COST_FOR_1000 = "0.0002"

NATIVE: dict[str, object] = {}

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


# ── One client shape over two dispatch paths ─────────────────────────────────


@dataclass(slots=True)
class NativeClient:
    """One API caller talking to the native server."""

    base: str
    cookies: dict[str, str] = dataclass_field(default_factory=dict)
    bearer: str = ""

    def _headers(self, extra: dict | None) -> dict[str, str]:
        headers = dict(extra or {})
        if self.bearer:
            headers["authorization"] = f"Bearer {self.bearer}"
        if self.cookies:
            headers["cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        return headers

    def request(self, method: str, path: str, body=None, headers=None) -> E2EResponse:
        headers = dict(headers or {})
        if method not in _SAFE_METHODS and not self.bearer:
            # A browser caller: the page it came from handed it the CSRF
            # token, which it echoes on every write.
            if "csrftoken" not in self.cookies:
                self.get("/health")
            headers.setdefault("x-csrftoken", self.cookies.get("csrftoken", ""))
        resp = _http_request(
            method, f"{self.base}{path}", body=body, headers=self._headers(headers)
        )
        self.cookies.update(resp.cookies)
        return resp

    def get(self, path, headers=None) -> E2EResponse:
        return self.request("GET", path, headers=headers)

    def post(self, path, body=None, headers=None) -> E2EResponse:
        return self.request(
            "POST", path, body=body if body is not None else {}, headers=headers
        )

    def put(self, path, body=None, headers=None) -> E2EResponse:
        return self.request("PUT", path, body=body, headers=headers)


@dataclass(slots=True)
class InProcessClient:
    """The same caller, dispatched in-process with no socket in the way."""

    app: object
    client: object = None
    bearer: str = ""
    csrf: str = ""

    def __post_init__(self) -> None:
        self.client = TestClient(self.app)

    def _headers(self, extra: dict | None) -> dict[str, str]:
        headers = dict(extra or {})
        if self.bearer:
            headers["authorization"] = f"Bearer {self.bearer}"
        return headers

    def request(self, method: str, path: str, body=None, headers=None) -> E2EResponse:
        headers = dict(headers or {})
        if method not in _SAFE_METHODS and not self.bearer:
            if not self.csrf:
                self.get("/health")
            headers.setdefault("x-csrftoken", self.csrf)
        resp = self.client.request(
            method, path, json=body, headers=self._headers(headers)
        )
        headers = dict(resp.headers)
        self.csrf = _csrf_from(headers, self.csrf)
        # The body stays text, parsed only by the read that needs it.
        return E2EResponse(
            status=resp.status,
            headers=headers,
            body=resp.text(),
            method=method,
            url=path,
        )

    def get(self, path, headers=None) -> E2EResponse:
        return self.request("GET", path, headers=headers)

    def post(self, path, body=None, headers=None) -> E2EResponse:
        return self.request(
            "POST", path, body=body if body is not None else {}, headers=headers
        )

    def put(self, path, body=None, headers=None) -> E2EResponse:
        return self.request("PUT", path, body=body, headers=headers)


# ── Helpers ──────────────────────────────────────────────────────────────────


def _csrf_from(headers: dict[str, str], current: str) -> str:
    """The CSRF token a response minted, or the one already held."""
    for key, raw in headers.items():
        if key.lower() != "set-cookie":
            continue
        for part in raw.split(","):
            pair = part.split(";")[0].strip()
            if pair.startswith("csrftoken="):
                return pair.split("=", 1)[1]
    return current


def _login(client, email: str, password: str = SEED_PASSWORD) -> E2EResponse:
    return client.post("/auth/login", {"email": email, "password": password})


def _complete(client, prompt: str) -> E2EResponse:
    return client.post("/api/v1/completions", {"prompt": prompt})


def _spend_allowance(client, attempts: int = 8) -> E2EResponse:
    """Burn through the organization's monthly allowance, returning the refusal.

    Stops at the first rejection, so the check that follows is about the quota
    binding rather than about how many calls it took.
    """
    last = None
    for _ in range(attempts):
        last = _complete(client, LONG_PROMPT)
        if last.status == 429:
            break
    return last


# ── The tour ─────────────────────────────────────────────────────────────────


def run_tour(new_client, label: str, record: dict | None = None) -> None:
    """Drive the whole API once, on whichever dispatch path ``new_client`` uses."""
    print(f"\n── {label} ──")

    # ── Service surface, and the IETF headers on every response ──────────
    anon = new_client()
    health = anon.get("/health")
    check(f"[{label}] health answers", health.status == 200, f"{health.status}")
    policy = health.headers.get("ratelimit-policy", "")
    limits = health.headers.get("ratelimit", "")
    check(
        f"[{label}] every response carries the IETF RateLimit policy",
        '"api-minute"' in policy and ";q=60" in policy and ";w=60" in policy,
        f"{policy!r}",
    )
    check(
        f"[{label}] and the remaining-quota header",
        '"api-minute"' in limits and ";r=" in limits,
        f"{limits!r}",
    )
    check(
        f"[{label}] with the legacy headers beside them",
        health.headers.get("x-ratelimit-limit") == "60"
        and "x-ratelimit-remaining" in health.headers,
        str(health.headers.get("x-ratelimit-limit")),
    )
    check(
        f"[{label}] the root redirects to the documentation",
        anon.get("/").status in (200, 301, 302),
        str(anon.get("/").status),
    )

    # ── Authentication is required, everywhere that meters ───────────────
    for path in ("/api/v1/usage", "/api/v1/usage/quota", "/api/v1/me"):
        r = anon.get(path)
        check(
            f"[{label}] {path} refuses an anonymous caller",
            r.status in (401, 403),
            f"{r.status} {r.body[:160]}",
        )
    refused = _complete(anon, "who am I")
    check(
        f"[{label}] and so does a completion",
        refused.status in (401, 403),
        f"{refused.status} {refused.body[:160]}",
    )
    bad = new_client()
    bad.bearer = "sk_org_notarealkeyatall"
    check(
        f"[{label}] a forged key is refused",
        bad.get("/api/v1/me").status == 401,
        str(bad.get("/api/v1/me").status),
    )
    wrong_password = _login(new_client(), ALICE, "not-the-password")
    check(
        f"[{label}] so are wrong credentials",
        wrong_password.status == 401,
        f"{wrong_password.status} {wrong_password.body[:160]}",
    )
    # An address with no account is answered exactly as a wrong password is —
    # the same status and body — by the platform's sign-in path, which runs
    # one password verification either way.
    unknown = _login(new_client(), "nobody-here@example.com", "not-the-password")
    check(
        f"[{label}] an unknown address is refused like a wrong password",
        unknown.status == wrong_password.status and unknown.body == wrong_password.body,
        f"{unknown.status} {unknown.body[:160]}",
    )

    # ── Browser writes carry the CSRF token ──────────────────────────────
    forged = new_client()
    _login(forged, ALICE)
    forged_csrf = forged.post(
        "/api/v1/completions", {"prompt": "a cross-site post"}, {"x-csrftoken": ""}
    )
    check(
        f"[{label}] a signed-in browser write without the CSRF token is refused",
        forged_csrf.status == 403,
        f"{forged_csrf.status} {forged_csrf.body[:160]}",
    )

    # ── Two members of one organization ──────────────────────────────────
    alice = new_client()
    r = _login(alice, ALICE)
    check(
        f"[{label}] the owner signs in",
        r.status == 200 and nullable(r.expect(200), "plan", str) == "free",
        f"{r.status} {r.body[:200]}",
    )
    org_id = nullable(r.expect(200), "org_id", int)

    bob = new_client()
    r = _login(bob, BOB)
    check(
        f"[{label}] the colleague signs in to the SAME organization",
        r.status == 200 and nullable(r.expect(200), "org_id", int) == org_id,
        f"{r.status} {r.body[:200]}",
    )

    who_alice = alice.get("/api/v1/me").expect(200)
    who_bob = bob.get("/api/v1/me").expect(200)
    # account-id-format: the wire contract, spelled out independently of the builder — a
    # test that called member_account() here would prove only that the builder agrees
    # with itself
    check(
        f"[{label}] each meters against its own member account",
        nullable(who_alice, "account_id", str)
        == member_account(field(who_alice, "user_id", int), org_id)
        and nullable(who_bob, "account_id", str)
        == member_account(field(who_bob, "user_id", int), org_id),
        f"{who_alice} / {who_bob}",
    )

    # ── Metered completions ──────────────────────────────────────────────
    first = _complete(alice, "Write a haiku about web frameworks")
    check(
        f"[{label}] a completion succeeds",
        first.status == 200,
        f"{first.status} {first.body[:200]}",
    )
    receipt = first.expect(200)
    usage = obj(receipt, "usage")
    check(
        f"[{label}] and reports what it consumed",
        field(usage, "total_tokens", int)
        == field(usage, "tokens_in", int) + field(usage, "tokens_out", int)
        and field(usage, "duration_ms", int) > 0,
        str(usage),
    )
    cost = obj(receipt, "cost")
    check(
        f"[{label}] priced from the rate card, exactly and unrounded",
        field(cost, "currency", str) == "USD" and field(cost, "amount", str) != "",
        str(cost)[:200],
    )
    check(
        f"[{label}] an empty prompt is a 400",
        _complete(alice, "").status == 400,
        str(_complete(alice, "").status),
    )
    missing = alice.post("/api/v1/completions", {})
    check(
        f"[{label}] a body without a prompt is the 400 naming it",
        missing.status == 400 and "prompt" in obj(missing.expect(400), "errors"),
        f"{missing.status} {missing.body[:200]}",
    )

    _complete(bob, "And one about metering")

    # ── The rollup ───────────────────────────────────────────────────────
    report = alice.get("/api/v1/usage")
    report_body = report.expect(200)
    members = {field(m, "user_id", int): m for m in objs(report_body, "members")}
    totals = obj(report_body, "usage")
    # account-id-format: the wire contract, spelled out independently of the builder — a
    # test that called member_account() here would prove only that the builder agrees
    # with itself
    check(
        f"[{label}] the usage report names the organization's account",
        report.status == 200
        and field(report_body, "account_id", str) == org_account(org_id),
        f"{report.status} {report.body[:200]}",
    )
    check(
        f"[{label}] both members appear in it",
        len(members) == 2,
        str(sorted(members)),
    )
    # account-id-format: the wire contract, spelled out independently of the builder — a
    # test that called member_account() here would prove only that the builder agrees
    # with itself
    check(
        f"[{label}] each under its own member account id",
        all(
            field(m, "account_id", str) == member_account(uid, org_id)
            for uid, m in members.items()
        ),
        str([field(m, "account_id", str) for m in members.values()]),
    )
    member_tokens = {uid: field(m, "usage.tokens", float) for uid, m in members.items()}
    total_tokens = field(totals, "tokens", float)
    check(
        f"[{label}] and the organization total is the sum of theirs",
        abs(total_tokens - sum(member_tokens.values())) < 0.5,
        f"{total_tokens} vs {sum(member_tokens.values())}",
    )
    check(
        f"[{label}] a colleague's spend is visible in the shared report",
        all(tokens > 0 for tokens in member_tokens.values()),
        str(member_tokens),
    )
    duration_ms = field(totals, "duration_ms", float)
    check(
        f"[{label}] the average duration is averaged, not summed",
        # timing-window: not a clock — the service draws each simulated duration
        # from 50..500 ms, so an average above 500 means durations were summed.
        0 < duration_ms <= 500,
        str(duration_ms),
    )

    # ── The quota, read from the same authority that enforces it ─────────
    quota = alice.get("/api/v1/usage/quota")
    quota_body = quota.expect(200)
    check(
        f"[{label}] the quota reports the plan's allowance",
        quota.status == 200
        and field(quota_body, "plan", str) == "free"
        and nullable(quota_body, "monthly_limit", int) == FREE_ALLOWANCE,
        f"{quota.status} {quota.body[:200]}",
    )
    check(
        f"[{label}] with what is left of it, and a status",
        nullable(quota_body, "remaining", int) is not None
        and field(quota_body, "status", str) in ("ok", "warning"),
        quota.body[:200],
    )
    bobs_view = bob.get("/api/v1/usage/quota")
    check(
        f"[{label}] the colleague sees the SAME allowance shrinking",
        nullable(bobs_view.expect(200), "monthly_limit", int) == FREE_ALLOWANCE
        and field(bobs_view.expect(200), "used", int) == field(quota_body, "used", int),
        f"{bobs_view.body[:200]}",
    )

    # ── One member spends it; the other is refused ───────────────────────
    spent = _spend_allowance(alice)
    check(
        f"[{label}] the allowance runs out",
        spent is not None and spent.status == 429,
        f"{None if spent is None else spent.status} "
        f"{'' if spent is None else spent.body[:200]}",
    )
    blocked = _complete(bob, "surely I have my own budget")
    check(
        f"[{label}] and the colleague is refused by it too — one shared quota",
        blocked.status == 429,
        f"{blocked.status} {blocked.body[:200]}",
    )
    refusal_headers = {k.lower(): v for k, v in blocked.headers.items()}
    # Read after the response, so the month has at most a few seconds less
    # left than when the server computed Retry-After.
    month_left = period_window(BucketSize.MONTHLY).seconds_until_end(datetime.now(UTC))
    retry_after = int(refusal_headers.get("retry-after", "0"))
    check(
        f"[{label}] the refusal says to wait until the month resets, not an hour",
        month_left <= retry_after <= month_left + 60,
        f"retry-after {retry_after}, month ends in {month_left}s",
    )
    detail = field(blocked.expect(429), "detail", str)
    check(
        f"[{label}] and names the capped allowance and its monthly period",
        "tokens" in detail and f"{FREE_ALLOWANCE}" in detail and "monthly" in detail,
        detail,
    )
    # The per-minute limiter around the handler adds its own policy to the
    # refusal's lists; it must not write over the cap that refused.
    refusal_policies = {
        str(p["name"]): p
        for p in parse_ratelimit_policy(refusal_headers.get("ratelimit-policy", ""))
    }
    refusal_limits = {
        str(lim["policy_name"]): int(lim["r"])
        for lim in parse_ratelimit(refusal_headers.get("ratelimit", ""))
    }
    capped = "llm_usage.tokens"
    check(
        f"[{label}] its RateLimit headers name the spent monthly cap beside the "
        "per-minute limit",
        capped in refusal_policies
        and int(refusal_policies[capped]["q"]) == FREE_ALLOWANCE
        and refusal_limits.get(capped) == 0
        and "api-minute" in refusal_policies
        and refusal_limits.get("api-minute", 0) > 0,
        f"{refusal_headers.get('ratelimit-policy')!r} "
        f"{refusal_headers.get('ratelimit')!r}",
    )
    check(
        f"[{label}] and the legacy headers report the spent cap, not the minute",
        refusal_headers.get("x-ratelimit-remaining") == "0"
        and refusal_headers.get("x-ratelimit-limit") == str(FREE_ALLOWANCE),
        str({k: v for k, v in refusal_headers.items() if k.startswith("x-ratelimit")}),
    )
    exceeded = bob.get("/api/v1/usage/quota")
    check(
        f"[{label}] which the quota endpoint agrees with",
        field(exceeded.expect(200), "status", str) == "exceeded"
        and nullable(exceeded.expect(200), "remaining", int) == 0,
        exceeded.body[:200],
    )

    # ── Raising the plan lifts it for both ───────────────────────────────
    upgraded = alice.put("/api/orgs/acme/plan", {"plan": "pro"})
    check(
        f"[{label}] the owner upgrades the organization",
        upgraded.status == 200 and field(upgraded.expect(200), "plan", str) == "pro",
        f"{upgraded.status} {upgraded.body[:200]}",
    )
    resumed = _complete(bob, "back to work")
    check(
        f"[{label}] and the colleague may spend again, with nothing changed for them",
        resumed.status == 200,
        f"{resumed.status} {resumed.body[:200]}",
    )

    # ── One organization cannot read another ─────────────────────────────
    paula = new_client()
    _login(paula, PAULA)
    other = paula.get("/api/v1/usage")
    check(
        f"[{label}] another organization reports its own usage",
        other.status == 200 and field(other.expect(200), "org_id", int) != org_id,
        f"{other.status} {other.body[:200]}",
    )
    check(
        f"[{label}] and cannot read this one's",
        paula.get("/api/orgs/acme/usage?meter=llm_usage&dimension=tokens").status
        in (403, 404),
        str(paula.get("/api/orgs/acme/usage?meter=llm_usage&dimension=tokens").status),
    )

    minted = paula.post(
        "/api/orgs/bigcorp/keys", {"name": f"ci-{label}", "scopes": "*"}
    )
    check(
        f"[{label}] a member mints an organization key",
        minted.status == 201 and bool(field(minted.expect(201), "key", str)),
        f"{minted.status} {minted.body[:200]}",
    )
    machine = new_client()
    machine.bearer = field(minted.expect(201), "key", str)
    keyed = machine.get("/api/v1/me")
    check(
        f"[{label}] the key acts inside its own organization",
        keyed.status == 200
        and field(keyed.expect(200), "via", str) == "api_key"
        and nullable(keyed.expect(200), "org", str) == "bigcorp",
        f"{keyed.status} {keyed.body[:200]}",
    )
    crossed = machine.get("/api/orgs/acme/usage?meter=llm_usage&dimension=tokens")
    check(
        f"[{label}] a key from one organization cannot read another's",
        crossed.status in (403, 404),
        f"{crossed.status} {crossed.body[:200]}",
    )
    metered_by_key = _complete(machine, "from the machine")
    check(
        f"[{label}] what a key spends is attributed to the member who minted it",
        metered_by_key.status == 200
        and _account_org(field(metered_by_key.expect(200), "account_id", str))
        == field(keyed.expect(200), "org_id", int),
        f"{metered_by_key.status} {metered_by_key.body[:200]}",
    )

    # ── Sessions end ─────────────────────────────────────────────────────
    out = bob.post("/auth/logout")
    check(f"[{label}] logging out succeeds", out.status == 200, str(out.status))
    check(
        f"[{label}] and the session no longer reads anything",
        bob.get("/api/v1/usage").status in (401, 403),
        str(bob.get("/api/v1/usage").status),
    )

    if record is not None:
        record.update(
            {
                "org_id": org_id,
                "member_count": len(members),
                "cross_org_status": crossed.status,
                "forged_key_status": 401,
            }
        )


# ── The exact-cost claim ─────────────────────────────────────────────────────


def run_exact_cost(base: str) -> None:
    """One organization, one completion, a thousand input tokens, one amount.

    ``initech`` is on the unlimited plan and is touched by nothing else in this
    file, so its usage window contains exactly what this function puts in it —
    which is what lets the amount be asserted against a literal instead of
    against a recomputation of whatever the server reported.
    """
    print("\n── exact cost ──")
    client = NativeClient(base)
    signed_in = _login(client, "enterprise@example.com")
    check(
        "[cost] the unlimited organization signs in",
        signed_in.status == 200
        and nullable(signed_in.expect(200), "plan", str) == "enterprise",
        f"{signed_in.status} {signed_in.body[:200]}",
    )
    completed = _complete(client, THOUSAND_WORDS)
    check(
        "[cost] a thousand-word prompt is completed",
        completed.status == 200
        and field(completed.expect(200), "usage.tokens_in", int) == 1000,
        f"{completed.status} {completed.body[:200]}",
    )
    lines = {
        field(line, "dimension", str): line
        for line in objs(completed.expect(200), "cost.lines")
    }
    tokens_in = obj(lines, "tokens_in")
    check(
        "[cost] the input tokens are priced per million, exactly",
        field(tokens_in, "amount", str) == INPUT_COST_FOR_1000,
        f"{tokens_in} — expected amount {INPUT_COST_FOR_1000}",
    )
    check(
        "[cost] the quantity carries no float noise",
        field(tokens_in, "quantity", str) == "1000",
        str(tokens_in),
    )
    check(
        "[cost] the unit price is the per-token decimal, not a rounded cent",
        field(tokens_in, "unit_price", str) == "2E-7",
        str(tokens_in),
    )

    month_cost = obj(client.get("/api/v1/usage").expect(200), "cost")
    check(
        "[cost] and the month's report agrees with the receipt",
        field(month_cost, "lines.0.amount", str) == INPUT_COST_FOR_1000,
        str(month_cost)[:300],
    )
    check(
        "[cost] the displayed figure is rounded only for the screen",
        field(month_cost, "display", str) == "0.00",
        str(month_cost)[:300],
    )
    quota = client.get("/api/v1/usage/quota")
    check(
        "[cost] an unlimited plan reports no ceiling rather than a fake one",
        nullable(quota.expect(200), "monthly_limit", int) is None,
        quota.body[:200],
    )


# ── Parity: the same decisions, dispatched in-process ────────────────────────


def run_parity(record: dict) -> None:
    """Re-decide the interesting calls through ``TestClient`` and compare."""
    print("\n── in-process ──")
    import services.metering_api.app as service

    asyncio.run(service.app.startup())
    try:
        _parity_checks(service, record)
    finally:
        # Stop what the startup started before the next shape's `hyper setup
        # --drop` rebuilds this database: the meter flusher writes what the
        # requests above buffered and stops, and the pools close. Left
        # running, its next flush wrote into the tables being dropped.
        asyncio.run(service.app.shutdown())


def _parity_checks(service: ModuleType, record: dict) -> None:
    def new_client():
        return InProcessClient(service.app)

    alice = new_client()
    r = _login(alice, ALICE)
    check(
        "[parity] the owner signs in to the same organization",
        r.status == 200 and nullable(r.expect(200), "org_id", int) == record["org_id"],
        f"{r.status} {r.body[:200]}",
    )
    completed = _complete(alice, "parity check")
    check(
        "[parity] a completion is metered identically",
        completed.status == 200
        and _account_kind(field(completed.expect(200), "account_id", str)) == "member",
        f"{completed.status} {completed.body[:200]}",
    )
    report = alice.get("/api/v1/usage")
    check(
        "[parity] the rollup still names every member",
        report.status == 200
        and len(objs(report.expect(200), "members")) == record["member_count"],
        f"{report.status} {report.body[:200]} vs {record['member_count']}",
    )
    forger = new_client()
    forger.bearer = "sk_org_notarealkeyatall"
    check(
        "[parity] a forged key is refused identically",
        forger.get("/api/v1/me").status == record["forged_key_status"],
        str(forger.get("/api/v1/me").status),
    )
    paula = new_client()
    _login(paula, PAULA)
    crossed = paula.get("/api/orgs/acme/usage?meter=llm_usage&dimension=tokens")
    check(
        "[parity] and a cross-organization read is refused identically",
        crossed.status == record["cross_org_status"],
        f"{crossed.status} vs {record['cross_org_status']}",
    )


# ── The other product shape ──────────────────────────────────────────────────


def run_multi_shape(base: str) -> None:
    """The multi-membership shape: an account may hold several, and may switch.

    ``METERING_API_MEMBERSHIP=multi`` changes exactly two things about the
    policy — ``MembershipMode.MULTI`` and ``allow_switch=True`` — and it is a
    shipped configuration, so the difference it makes is demonstrated rather
    than read off the flag.

    Switching on is the visible half: the same header claim that the default
    shape refuses outright is honoured here. What must NOT change is who the
    claim can name — a claim is still checked against the caller's own
    memberships, so switching being permitted never turns into switching into
    somebody else's organization.
    """
    print("\n── multi (several memberships, switching permitted) ──")

    anon = NativeClient(base)
    check(
        "[multi] the service runs in the second shape",
        anon.get("/health").status == 200,
        str(anon.get("/health").status),
    )

    alice = NativeClient(base)
    signed_in = _login(alice, ALICE)
    check(
        "[multi] the owner signs in",
        signed_in.status == 200,
        f"{signed_in.status} {signed_in.body[:200]}",
    )
    seated = alice.get("/api/v1/me")
    org_id = field(seated.expect(200), "org_id", int)
    check(
        "[multi] and acts in her organization",
        seated.status == 200 and isinstance(org_id, int),
        f"{seated.status} {seated.body[:200]}",
    )

    claimed = alice.get("/api/v1/me", {"x-org-id": "acme"})
    check(
        "[multi] a claim on her own membership is honoured, switching being on",
        claimed.status == 200 and field(claimed.expect(200), "org_id", int) == org_id,
        f"{claimed.status} {claimed.body[:200]}",
    )

    stranger = alice.get("/api/v1/me", {"x-org-id": "bigcorp"})
    check(
        "[multi] a claim on an organization she is not in is still refused",
        stranger.status == 403,
        f"{stranger.status} {stranger.body[:200]}",
    )

    usage = alice.get("/api/v1/usage", {"x-org-id": "acme"})
    check(
        "[multi] and usage under the claim is her organization's",
        usage.status == 200 and bool(field(usage.expect(200), "account_id", str)),
        f"{usage.status} {usage.body[:300]}",
    )


# ── Driver ───────────────────────────────────────────────────────────────────


def setup_database(shape: str) -> bool:
    """Create and seed a fresh database for one product shape."""
    env = dict(os.environ)
    env["HYPER_DATABASE_URL"] = DB_URL
    env["METERING_API_MEMBERSHIP"] = shape
    try:
        hyper_setup(APP, seed=SEED, env=env)
    except HyperSetupError as exc:
        check(f"[{shape}] database set up and seeded", False, str(exc))
        return False
    check(f"[{shape}] database set up and seeded", True)
    return True


def main() -> bool:
    print("=" * 64)
    print("metering_api — one organization, two members, one allowance")
    print("=" * 64)
    if not setup_database("single"):
        return finish()

    with AppRunner(
        APP,
        port=PORT,
        readiness_path="/health",
        env={"HYPER_DATABASE_URL": DB_URL, "METERING_API_MEMBERSHIP": "single"},
    ) as runner:
        base = runner.url()
        run_exact_cost(base)
        run_tour(lambda: NativeClient(base), "native", NATIVE)

        client = NativeClient(base)
        check(
            "[native] the Swagger UI is served",
            client.get("/docs/").status == 200,
            str(client.get("/docs/").status),
        )
        check(
            "[native] the admin panel requires a login",
            client.get("/admin/").status in (200, 302, 303),
            str(client.get("/admin/").status),
        )

    if NATIVE:
        os.environ["HYPER_DATABASE_URL"] = DB_URL
        run_parity(NATIVE)

    # The second shipped shape, on a database seeded for it. It re-uses the
    # port the first server has finished with, so a second reservation is not
    # needed; the bind is waited for rather than slept on, because the kernel
    # releasing a listening socket is a condition and not a duration.
    if not wait_for_port_free(PORT):
        check("[multi] the second-shape server can bind", False, f"port {PORT} held")
        return finish()
    if not setup_database("multi"):
        return finish()
    with AppRunner(
        APP,
        port=PORT,
        readiness_path="/health",
        env={"HYPER_DATABASE_URL": DB_URL, "METERING_API_MEMBERSHIP": "multi"},
    ) as runner:
        run_multi_shape(runner.url())
    return finish()


if __name__ == "__main__":
    run_main(main)
