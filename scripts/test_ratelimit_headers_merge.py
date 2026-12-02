# hyper-test: unit
"""A limiter keeps the RateLimit policies a response already names.

What was wrong: ``RateLimitMiddleware._set_ratelimit_headers`` (and the shared
``set_ratelimit_headers`` the tiered and rule-based limiters call) assigned
``ratelimit-policy`` / ``ratelimit`` / ``x-ratelimit-*`` outright. A response
that already named a limit lost it: a handler's ``QuotaExceeded`` refusal —
429, "the month's token allowance is spent", ``RateLimit-Policy`` naming the
monthly cap with nothing left — went out naming only the per-minute limiter
around it with 59 requests to spare. A client pacing itself by the headers read
that it could keep going; the one limit that had actually refused it was gone.

The IETF fields are lists. The fix merges: every policy the response named is
kept, this limiter's is added, a policy two limiters both name appears once
with the lower remaining, and the single-valued legacy headers report the
limit with the least left. A response nothing else touched keeps the exact
precomputed fast path.

What the test proves, through the real middleware chain:

- a ``QuotaExceeded`` raised by the handler reaches the client with both the
  quota's policy and the limiter's, the quota's ``r=0``, its Retry-After, and
  legacy headers naming the quota (the lowest remaining);
- a plain response carries exactly the limiter's own single policy, as before;
- two stacked limiters with different policies both appear and the legacy
  headers name the tighter; two naming the same policy appear once, at the
  lower remaining;
- the tiered limiter merges the same way;
- the platform's own client (``RateLimitState``) reads the merged headers and
  finds the quota as the most restrictive policy.
"""

from datetime import UTC, datetime

from hyperdjango import HyperApp
from hyperdjango.metering import BucketSize, QuotaExceeded, period_window
from hyperdjango.ratelimit import (
    InMemoryRateLimitBackend,
    RateLimitMiddleware,
    TieredRateLimitMiddleware,
)
from hyperdjango.ratelimit_client import (
    RateLimitState,
    parse_ratelimit,
    parse_ratelimit_policy,
)
from hyperdjango.response import Response
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, run_main

QUOTA_POLICY = "llm.tokens"


def _refusal() -> QuotaExceeded:
    window = period_window(BucketSize.MONTHLY)
    return QuotaExceeded(
        meter="llm",
        dimension="tokens",
        unit="tokens",
        window=window,
        limit_value=1000,
        remaining=0,
        retry_after=window.seconds_until_end(datetime.now(UTC)),
    )


def _app(*limiters) -> HyperApp:
    app = HyperApp(title="ratelimit-merge", debug=False)
    for limiter in limiters:
        app.use(limiter)

    @app.get("/quota")
    async def quota(request):
        raise _refusal()

    @app.get("/plain")
    async def plain(request):
        return Response.json({"ok": True})

    return app


def _limiter(name: str, max_requests: int) -> RateLimitMiddleware:
    return RateLimitMiddleware(
        max_requests=max_requests,
        window_seconds=60,
        policy_name=name,
        backend=InMemoryRateLimitBackend(),
    )


def _names(value: str) -> list[str]:
    return [str(p["name"]) for p in parse_ratelimit_policy(value)]


def _remaining(value: str) -> dict[str, int]:
    return {str(lim["policy_name"]): int(lim["r"]) for lim in parse_ratelimit(value)}


def test_quota_refusal_keeps_its_policy() -> None:
    client = TestClient(_app(_limiter("api-minute", 60)))
    resp = client.get("/quota")
    headers = {k.lower(): v for k, v in resp.headers.items()}
    policy = headers.get("ratelimit-policy", "")
    check(
        "the refusal is the handler's 429",
        resp.status == 429,
        f"{resp.status} {resp.text()}",
    )
    check(
        "RateLimit-Policy lists the quota and the limiter",
        sorted(_names(policy)) == sorted([QUOTA_POLICY, "api-minute"]),
        policy,
    )
    check(
        "the quota's policy keeps its limit, unit and monthly window",
        f'"{QUOTA_POLICY}";q=1000;w=' in policy and 'qu="tokens"' in policy,
        policy,
    )
    remaining = _remaining(headers.get("ratelimit", ""))
    check(
        "RateLimit reports the quota spent and the limiter's own count",
        remaining == {QUOTA_POLICY: 0, "api-minute": 59},
        headers.get("ratelimit", ""),
    )
    window = period_window(BucketSize.MONTHLY)
    month_left = window.seconds_until_end(datetime.now(UTC))
    retry_after = int(headers.get("retry-after", "0"))
    check(
        "Retry-After is still the quota's reset",
        month_left <= retry_after <= month_left + 60,
        f"{retry_after} vs {month_left}",
    )
    check(
        "the legacy headers name the limit with the least left: the quota",
        headers.get("x-ratelimit-remaining") == "0"
        and headers.get("x-ratelimit-limit") == "1000",
        str({k: v for k, v in headers.items() if k.startswith("x-ratelimit")}),
    )

    state = RateLimitState()
    state.update_from_headers(resp.status, headers)
    tightest = state.most_restrictive_policy()
    check(
        "the platform's client finds the quota the most restrictive policy",
        tightest is not None and tightest.name == QUOTA_POLICY,
        "" if tightest is None else tightest.name,
    )


def test_plain_response_unchanged() -> None:
    client = TestClient(_app(_limiter("api-minute", 60)))
    resp = client.get("/plain")
    headers = {k.lower(): v for k, v in resp.headers.items()}
    check(
        "a response no limit touched carries exactly the limiter's policy",
        headers.get("ratelimit-policy") == '"api-minute";q=60;w=60'
        and _remaining(headers.get("ratelimit", "")) == {"api-minute": 59}
        and headers.get("x-ratelimit-limit") == "60"
        and headers.get("x-ratelimit-remaining") == "59",
        str(headers),
    )


def test_stacked_limiters() -> None:
    # Installed outer first: the inner (per-second) limiter sets its headers
    # first on the way out, and the outer one merges into them.
    client = TestClient(_app(_limiter("per-hour", 1000), _limiter("per-burst", 3)))
    client.get("/plain")
    resp = client.get("/plain")
    headers = {k.lower(): v for k, v in resp.headers.items()}
    check(
        "two limiters with different policies both appear",
        sorted(_names(headers.get("ratelimit-policy", ""))) == ["per-burst", "per-hour"]
        and _remaining(headers.get("ratelimit", ""))
        == {"per-burst": 1, "per-hour": 998},
        str(headers),
    )
    check(
        "the legacy headers name the tighter one",
        headers.get("x-ratelimit-limit") == "3"
        and headers.get("x-ratelimit-remaining") == "1",
        str(headers),
    )

    same = TestClient(_app(_limiter("default", 100), _limiter("default", 5)))
    resp = same.get("/plain")
    headers = {k.lower(): v for k, v in resp.headers.items()}
    check(
        "two limiters naming one policy list it once, at the lower remaining",
        _names(headers.get("ratelimit-policy", "")) == ["default"]
        and headers.get("ratelimit-policy") == '"default";q=5;w=60'
        and _remaining(headers.get("ratelimit", "")) == {"default": 4},
        str(headers),
    )


def test_tiered_limiter_merges() -> None:
    tiered = TieredRateLimitMiddleware(
        tiers={"free": {"max_requests": 30, "window": 60}},
        default_tier="free",
        backend=InMemoryRateLimitBackend(),
    )
    client = TestClient(_app(tiered))
    resp = client.get("/quota")
    headers = {k.lower(): v for k, v in resp.headers.items()}
    check(
        "the tiered limiter keeps the quota's policy too",
        sorted(_names(headers.get("ratelimit-policy", "")))
        == sorted([QUOTA_POLICY, "free"])
        and _remaining(headers.get("ratelimit", "")) == {QUOTA_POLICY: 0, "free": 29}
        and headers.get("x-ratelimit-remaining") == "0"
        and headers.get("x-ratelimit-tier") == "free",
        str(headers),
    )


def main() -> bool:
    test_quota_refusal_keeps_its_policy()
    test_plain_response_unchanged()
    test_stacked_limiters()
    test_tiered_limiter_merges()
    return finish()


if __name__ == "__main__":
    run_main(main)
