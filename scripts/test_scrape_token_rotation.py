#!/usr/bin/env python3
# hyper-test: unit
"""A scrape token rotates without a gap: ``TELEMETRY_SCRAPE_TOKEN_FALLBACKS``.

What was wrong. ``TELEMETRY_SCRAPE_TOKEN`` was the one credential a gated
``/metrics`` admitted, so rotating it was a race: the moment the servers took
the new token, every Prometheus still presenting the old one was refused (and
its series went dark) until its credentials file changed too -- the key
rotation runbook could only say "accept a gap".

What the fix is. ``TELEMETRY_SCRAPE_TOKEN_FALLBACKS`` lists previous tokens a
scrape may still present beside the current one. A rotation is: set the new
token with the old one as a fallback, move every scraper, drop the fallback.
Fallbacks are honoured only beside a current token (with none configured the
no-token rule applies: served with ``DEBUG`` on only), and every entry is held
to the token's own validation.

What this proves, through a real HyperApp and TestClient with ``DEBUG`` off:
the current token and a fallback are both served; another token is refused
(the unified 404); with the fallback dropped the old token is
refused; with no current token a fallback admits nothing; the setting refuses
an entry too short, with whitespace, or empty.

Measured peak RSS: ~82 MB.
"""

from hyperdjango import HyperApp, Response
from hyperdjango.conf import scrape_authorization, validate_scrape_token_fallbacks
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, override_setting, run_main

OLD = "the-old-scrape-token-24c"
NEW = "the-new-scrape-token-24c"
OTHER = "some-other-token-of-24ch"
SCRAPED = b"# HELP scraped 1\n"


async def handler(request) -> Response:
    return Response(body=SCRAPED, content_type="text/plain; version=0.0.4")


def build() -> TestClient:
    app = HyperApp(title="scrape-token-rotation")
    app.mount_metrics(handler)
    return TestClient(app)


def served(client: TestClient, token: str) -> bool:
    response = client.get(
        "/metrics", headers={"authorization": scrape_authorization(token)}
    )
    return response.status == 200 and response.body == SCRAPED


def refused(value: list[str]) -> bool:
    try:
        validate_scrape_token_fallbacks(value)
    except ValueError:
        return True
    return False


def main() -> bool:
    client = build()
    with override_setting("DEBUG", False):
        with (
            override_setting("TELEMETRY_SCRAPE_TOKEN", NEW),
            override_setting("TELEMETRY_SCRAPE_TOKEN_FALLBACKS", [OLD]),
        ):
            check("the current token is served", served(client, NEW))
            check("a fallback (the previous token) is served", served(client, OLD))
            check("another token is refused", not served(client, OTHER))
        with (
            override_setting("TELEMETRY_SCRAPE_TOKEN", NEW),
            override_setting("TELEMETRY_SCRAPE_TOKEN_FALLBACKS", []),
        ):
            check(
                "with the fallback dropped, the old token is refused",
                not served(client, OLD),
            )
            check("…and the new one still served", served(client, NEW))
        with (
            override_setting("TELEMETRY_SCRAPE_TOKEN", ""),
            override_setting("TELEMETRY_SCRAPE_TOKEN_FALLBACKS", [OLD]),
        ):
            check(
                "with no current token, a fallback admits nothing",
                not served(client, OLD),
            )
    check("an entry shorter than a credential is refused", refused(["short"]))
    check("an entry with whitespace is refused", refused(["has a space in it, 24ch"]))
    check("an empty entry is refused", refused([""]))
    check("valid entries are accepted", not refused([OLD, OTHER]))
    return finish()


if __name__ == "__main__":
    run_main(main)
