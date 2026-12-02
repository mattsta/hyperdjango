"""
Notes API write-path wrk benchmark — wire-speed throughput on an INSERT.

Every read benchmark in this directory measures a path where no row is
written, which leaves the platform's most universal hot spot unmeasured:
`TimestampMixin.save()` stamps `created_at`/`updated_at` on every INSERT and
every UPDATE, and every model in the framework carries that mixin.

`POST /api/notes/` is the write shape to measure. It authenticates a session,
reads one row, INSERTs one through the ORM (so through `TimestampMixin.save()`)
and issues one atomic `F()` UPDATE — three database round trips around one
timestamped write, which is what an ordinary application endpoint looks like.

Read the result with the right expectation. A clock read is tens of
nanoseconds against a request costing hundreds of microseconds, so a change to
it is a sub-tenth-of-a-percent effect here and will sit inside the jitter band
this harness prints. That is not a reason to skip the measurement — it is the
reason to take it, because it is the only thing that can show a change made the
end-to-end path *worse*, which a microbenchmark of the operation alone cannot.

Run: uv run --no-sync python scripts/bench_write_wrk.py
"""

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _wrk_bench import WrkBenchmark, WrkConfig, WrkTarget, run_wrk_benchmark
from e2e_helper import SEED_PASSWORD, Session

PORT = 18804

# The seed always creates these two users and a fixed category list, so the
# benchmark needs no fixtures of its own.
BENCH_USER = "alice"

# `seed_password()` invents a random password per user unless a setting pins
# one, and the seed runs in a subprocess this script spawns. Pinning it here,
# before anything else imports, is what lets the post-start hook log in.
os.environ.setdefault("HYPER_SEED_PASSWORD", SEED_PASSWORD)

_NOTE_BODY = json.dumps(
    {
        "title": "wrk write benchmark note",
        "body": "Body text long enough to be a realistic row rather than a stub.",
        "category_id": 1,
    }
)

# Order matters: the write target runs LAST. It adds hundreds of thousands of
# rows to the table the read control queries, so measuring the read afterwards
# measures a different database than the read before it — which showed up as
# ±16% jitter on the control the first time this ran.
_TARGETS: list[WrkTarget] = [
    WrkTarget(
        "health",
        "/health",
        "GET /health (no DB baseline)",
    ),
    WrkTarget(
        "notes_list",
        "/api/notes/",
        "GET /api/notes/ (read control — same table, no write)",
    ),
    WrkTarget(
        "notes_create",
        "/api/notes/",
        "POST /api/notes/ (session auth + SELECT + ORM INSERT + F() UPDATE)",
        method="POST",
        body=_NOTE_BODY,
        headers=(("Content-Type", "application/json"),),
    ),
]


def _authenticate(base_url: str, targets: list[WrkTarget]) -> list[WrkTarget]:
    """Log in once and give every write target the session cookie and the
    CSRF token it must echo.

    Runs after the server is listening, because the cookie is something only
    the running server can issue — a pre-hook has nothing to log in to.
    """
    session = Session(base_url=base_url)
    response = session.post(
        "/auth/login", body={"username": BENCH_USER, "password": SEED_PASSWORD}
    )
    if response.status != 200:
        raise SystemExit(
            f"benchmark login failed: {response.status} {response.body[:200]}"
        )
    cookie = "; ".join(f"{k}={v}" for k, v in session.cookie_jar.items())
    if not cookie:
        raise SystemExit("benchmark login returned no session cookie")
    print(f"  authenticated as {BENCH_USER}; {len(cookie)} bytes of cookie")

    # Confirm the credential actually works on the target before spending
    # ninety seconds measuring how fast the server can return 401.
    probe = session.post(
        "/api/notes/",
        body={"title": "probe", "body": "probe", "category_id": 1},
    )
    if probe.status != 201:
        raise SystemExit(
            f"write probe failed: {probe.status} {probe.body[:200]} — "
            "the benchmark would have measured an error path"
        )

    # A cookie-authenticated write echoes the CSRF token the sign-in handed
    # the session, as every browser-side client of this API must.
    token = session.cookie_jar.get("csrftoken", "")
    if not token:
        raise SystemExit("benchmark login returned no CSRF token cookie")
    return [
        target.with_headers(("Cookie", cookie), ("X-CSRFToken", token))
        if target.method != "GET"
        else target
        for target in targets
    ]


def main() -> None:
    run_wrk_benchmark(
        WrkBenchmark(
            name="Notes API write path",
            app_spec="services.notes_api.app:app",
            port=PORT,
            targets=_TARGETS,
            setup_args=["--drop", "--yes", "--seed", "services.notes_api.seed:run"],
            output_slug="notes_write",
            # Five scored runs rather than three: the effect this benchmark exists
            # to bound is a fraction of a percent, so the median needs more
            # samples than a read benchmark does to mean anything at all.
            config=WrkConfig(multi_run=5),
            post_start_hook=_authenticate,
        )
    )


if __name__ == "__main__":
    main()
