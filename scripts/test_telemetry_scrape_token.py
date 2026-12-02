#!/usr/bin/env python3
# hyper-test: unit
"""The scrape-token gate (HyperPager row C36).

What was wrong: a service gating ``/metrics`` with a token of its own closed
the scrape to ``hyper doctor``, which probed it, was answered 404 and reported
"no route serves /metrics" — every check reading the running server's
exposition skipped. The service's own compare also raised ``TypeError`` (a
500) on a non-ASCII ``Authorization`` header.

What the fix is: ``TELEMETRY_SCRAPE_TOKEN``, a platform setting, read by the
one ``/metrics`` route every service mounts (``app.mount_metrics``, rule in
``hyperdjango.telemetry.scrape``) and by the doctor's probe.

What this proves, through a real HyperApp and TestClient:

* with a token: the token admits the scrape; no header, another token,
  another scheme, and a non-ASCII header are each the unified 404 (never a
  500);
* with no token: the scrape is served with DEBUG on and is the 404 with it
  off;
* ``permission=`` (the same route's option) admits a signed-in holder of the
  permission, with a token configured and with DEBUG off; a signed-in caller
  without it, and anyone anonymous, is the 404;
* the setting refuses what could not travel in a header (whitespace, control
  characters, non-ASCII) or is too short to be a credential; empty is no token.

The doctor's probe presenting the same setting's token is proven against the
running HyperPager (scripts/test_e2e_hyperpager_observability.py).
"""

from hyperdjango import HyperApp, Response
from hyperdjango.auth.user import SessionUser
from hyperdjango.conf import (
    SCRAPE_TOKEN_MIN_CHARS,
    scrape_authorization,
    validate_scrape_token,
)
from hyperdjango.telemetry import SCRAPE_SCHEME, presents_scrape_token
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, override_setting, run_main

TOKEN = "a-scrape-token-of-24-ch"
SCRAPED = b"# HELP scraped 1\n"


#: The permission the operator's form of the route declares.
READ_METRICS = "telemetry.read"


async def handler(request) -> Response:
    return Response(body=SCRAPED, content_type="text/plain; version=0.0.4")


def build() -> TestClient:
    app = HyperApp(title="scrape-token")
    app.mount_metrics(handler)
    return TestClient(app)


def build_with_permission() -> TestClient:
    """The operator's form: ``permission=``. A test middleware signs the
    caller in from the ``x-test-permissions`` header, as session auth would."""
    app = HyperApp(title="scrape-permission")

    async def sign_in(request, call_next):
        held = request.headers.get("x-test-permissions")
        if held is not None:
            request.user = SessionUser(
                {"id": 1, "username": "ops", "permissions": held.split(",")}
            )
        return await call_next(request)

    app.use(sign_in)
    app.mount_metrics(handler, permission=READ_METRICS)
    return TestClient(app)


def the_permission_option() -> None:
    client = build_with_permission()
    with (
        override_setting("TELEMETRY_SCRAPE_TOKEN", TOKEN),
        override_setting("DEBUG", False),
    ):
        holder = client.get("/metrics", headers={"x-test-permissions": READ_METRICS})
        scraper = client.get("/metrics", headers={"authorization": f"Scrape {TOKEN}"})
        other = client.get("/metrics", headers={"x-test-permissions": "other.read"})
        anonymous = client.get("/metrics")
    with (
        override_setting("TELEMETRY_SCRAPE_TOKEN", ""),
        override_setting("DEBUG", False),
    ):
        holder_no_token = client.get(
            "/metrics", headers={"x-test-permissions": READ_METRICS}
        )
        anonymous_no_token = client.get("/metrics")
    check(
        "permission=: the holder and the token are each served",
        holder.status == 200 and scraper.status == 200,
        repr((holder.status, scraper.status)),
    )
    check(
        "permission=: a caller without it and an anonymous one are the 404",
        unified_404(other) and unified_404(anonymous),
        repr((other.status, anonymous.status)),
    )
    check(
        "permission=, no token, DEBUG off: the holder is served, anyone else the 404",
        holder_no_token.status == 200 and unified_404(anonymous_no_token),
        repr((holder_no_token.status, anonymous_no_token.status)),
    )


def unified_404(response) -> bool:
    if response.status != 404:
        return False
    body = response.json()
    return body.get("status") == 404 and bool(body.get("detail"))


def with_a_token(client: TestClient) -> None:
    with override_setting("TELEMETRY_SCRAPE_TOKEN", TOKEN):
        admitted = client.get("/metrics", headers={"authorization": f"Scrape {TOKEN}"})
        refused = {
            "no header": client.get("/metrics"),
            "another token": client.get(
                "/metrics", headers={"authorization": f"Scrape {TOKEN}x"}
            ),
            "Bearer": client.get(
                "/metrics", headers={"authorization": f"Bearer {TOKEN}"}
            ),
            "non-ASCII": client.get(
                "/metrics", headers={"authorization": f"Scrape {TOKEN[:-1]}é"}
            ),
        }
    check(
        "with a token: it admits the scrape (the handler's exposition)",
        admitted.status == 200 and admitted.body == SCRAPED,
        repr((admitted.status, admitted.body[:80])),
    )
    check(
        "no header, another token, another scheme, a non-ASCII header: each "
        "the unified 404, never a 500",
        all(unified_404(r) for r in refused.values()),
        repr({k: (r.status, r.body[:80]) for k, r in refused.items()}),
    )


def without_a_token(client: TestClient) -> None:
    with override_setting("TELEMETRY_SCRAPE_TOKEN", ""):
        with override_setting("DEBUG", True):
            debug = client.get("/metrics")
        with override_setting("DEBUG", False):
            closed = client.get("/metrics")
    check(
        "no token: served with DEBUG on, the 404 with it off (fail closed)",
        debug.status == 200 and unified_404(closed),
        repr((debug.status, closed.status)),
    )


def refused_by(value: str) -> bool:
    try:
        validate_scrape_token(value)
    except ValueError:
        return True
    return False


def the_setting() -> None:
    refused = {
        "a space": "a-scrape-token with-space",
        "a tab": "a-scrape-token\twith-tab",
        "a newline": "a-scrape-token-with-newline\n",
        "non-ASCII": "a-scrape-token-with-é-chars",
        "too short": "x" * (SCRAPE_TOKEN_MIN_CHARS - 1),
    }
    check(
        "the setting refuses whitespace, control characters, non-ASCII and a "
        "token too short to be a credential",
        all(refused_by(v) for v in refused.values()),
        repr({k: refused_by(v) for k, v in refused.items()}),
    )
    check(
        "the setting accepts empty (no token) and a visible-ASCII token at the floor",
        not refused_by("") and not refused_by("x" * SCRAPE_TOKEN_MIN_CHARS),
    )
    check(
        "the header form is the scheme and the token; an empty token admits nothing",
        scrape_authorization(TOKEN) == f"{SCRAPE_SCHEME} {TOKEN}"
        and not presents_scrape_token(f"{SCRAPE_SCHEME} ", ""),
    )


def main() -> bool:
    client = build()
    with_a_token(client)
    without_a_token(client)
    the_permission_option()
    the_setting()
    return finish()


if __name__ == "__main__":
    run_main(main)
